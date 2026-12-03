import logging
import re
import time
from datetime import datetime
from typing import Any, NamedTuple

import pytz
import stashy
from jf_ingest import diagnostics, logging_helper
from requests.exceptions import ChunkedEncodingError, RequestException, RetryError
from tqdm import tqdm
from urllib3.exceptions import MaxRetryError

from jf_agent import download_and_write_streaming, write_file
from jf_agent.config_file_reader import GitConfig
from jf_agent.git import already_ingested_pr_window, pull_since_date_for_repo
from jf_agent.git.utils import get_matching_branches
from jf_agent.name_redactor import NameRedactor, sanitize_text

logger = logging.getLogger(__name__)

# stashy's Repos.all() sends no params, so Bitbucket Server falls back to a page
# size of 25. Ask for a full page instead: a 16,000 repo instance then costs ~16
# requests to enumerate rather than ~640.
REPO_PAGE_SIZE = 1000

# A run point-reads each allowlist entry in each project, so the cost is
# len(include_repos) * len(projects). Above this many reads the paged listing
# costs fewer requests, so it wins.
MAX_POINT_READS = 100

# stashy's branches() sends no limit either, so branch listing also pages at 25.
BRANCH_PAGE_SIZE = 1000

# A point read addresses a repo by slug. Bitbucket Server derives a slug from
# the repo name by lowercasing it and replacing each other character, so only an
# entry that is already slug-shaped is certain to address the repo it names.
_SLUG_SAFE_PATTERN = re.compile(r'^[a-z0-9._-]+$')

# Anything an API can raise about ONE repo. stashy's three error classes share no
# base, which is how a mid-run 401 escaped every handler and ended a 3,194-repo PR
# download early. git_pull must log and carry on instead.
_REPO_LEVEL_API_ERRORS = (
    stashy.errors.NotFoundException,
    stashy.errors.AuthenticationException,
    stashy.errors.GenericException,
    RetryError,
    MaxRetryError,
    ChunkedEncodingError,
    RequestException,
)


class ApiRepo(NamedTuple):
    """A Bitbucket Server repo as the phases need it.

    `resource` makes requests, `data` is the object the listing already
    returned. Carrying both means no phase has to refetch a repo it has.
    """

    resource: Any
    data: dict


_branch_redactor = NameRedactor(preserve_names=['master', 'develop'])
_project_redactor = NameRedactor()
_repo_redactor = NameRedactor()


@diagnostics.capture_timing()
@logging_helper.log_entry_exit(logger)
def load_and_dump(
    config: GitConfig,
    outdir: str,
    compress_output_files: bool,
    endpoint_git_instance_info: dict,
    bb_conn,
):
    write_file(outdir, 'bb_users', compress_output_files, get_users(bb_conn))

    bitbucket_projects = get_projects(
        bb_conn,
        config.git_include_projects,
        config.git_exclude_projects,
        config.git_redact_names_and_urls,
    )
    if not bitbucket_projects:
        logger.warn(" No projects and repositories available to agent: Please Check Configuration")
        return
    # turn a generator that produces (api_object, dict) pairs into separate lists of API objects and dicts
    api_projects, projects = zip(*bitbucket_projects)
    write_file(outdir, 'bb_projects', compress_output_files, projects)

    api_repos = None

    @diagnostics.capture_timing()
    @logging_helper.log_entry_exit(logger)
    def get_and_write_repos():
        nonlocal api_repos
        # turn a generator that produces (api_object, dict) pairs into separate lists of API objects and dicts
        api_repos, repos = zip(
            *get_repos(
                bb_conn,
                api_projects,
                config.git_include_repos,
                config.git_exclude_repos,
                config.git_redact_names_and_urls,
            )
        )
        write_file(outdir, 'bb_repos', compress_output_files, repos)
        return len(api_repos)

    get_and_write_repos()

    @diagnostics.capture_timing()
    @logging_helper.log_entry_exit(logger)
    def download_and_write_commits():
        return download_and_write_streaming(
            outdir,
            'bb_commits',
            compress_output_files,
            generator_func=get_commits_for_included_branches,
            generator_func_args=(
                bb_conn,
                api_repos,
                config.git_include_branches,
                config.git_strip_text_content,
                endpoint_git_instance_info,
                config.git_redact_names_and_urls,
                config.git_verbose,
                config.git_commit_lookback_days,
            ),
            item_id_dict_key='hash',
        )

    download_and_write_commits()

    @diagnostics.capture_timing()
    @logging_helper.log_entry_exit(logger)
    def download_and_write_prs():
        return download_and_write_streaming(
            outdir,
            'bb_prs',
            compress_output_files,
            generator_func=get_pull_requests,
            generator_func_args=(
                bb_conn,
                api_repos,
                config.git_strip_text_content,
                endpoint_git_instance_info,
                config.git_redact_names_and_urls,
                config.git_verbose,
            ),
            item_id_dict_key='id',
        )

    download_and_write_prs()


def datetime_from_bitbucket_server_timestamp(bb_server_timestamp_str):
    return datetime.fromtimestamp(float(bb_server_timestamp_str) / 1000).replace(tzinfo=pytz.utc)


def _standardize_user(user):
    if not user:
        return None

    return {
        'id': user.get('id', ''),
        'login': user.get('name', ''),
        'name': user.get('displayName', ''),
        'email': user.get('emailAddress', ''),
    }


@diagnostics.capture_timing()
@logging_helper.log_entry_exit(logger)
def get_users(client):
    logger.info(f'downloading bitbucket users... [!n]')
    users = [_standardize_user(user) for user in client.admin.users]
    logger.info('✓')
    return users


def _standardize_project(api_project, redact_names_and_urls):
    return {
        'id': api_project['id'],
        'login': api_project['key'],
        'name': (
            api_project.get('name')
            if not redact_names_and_urls
            else _project_redactor.redact_name(api_project.get('name'))
        ),
        'url': api_project['links']['self'][0]['href'] if not redact_names_and_urls else None,
    }


@diagnostics.capture_timing()
@logging_helper.log_entry_exit(logger)
def get_projects(client, include_projects, exclude_projects, redact_names_and_urls):
    logger.info(f'downloading bitbucket projects... [!n]')

    filters = []
    if include_projects:
        filters.append(lambda p: p['key'] in include_projects)
    if exclude_projects:
        filters.append(lambda p: p['key'] not in exclude_projects)

    projects = [
        (p, _standardize_project(p, redact_names_and_urls))
        for p in client.projects.list()
        if all(filt(p) for filt in filters)
    ]
    logger.info('✓')
    return projects


def _standardize_repo(api_project, api_repo, redact_names_and_urls, repo):
    # `repo` is the object the listing already returned. Refetching it here cost
    # one request per repo and told us only what we were already holding.

    name = (
        repo['name'] if not redact_names_and_urls else _project_redactor.redact_name(repo['name'])
    )
    url = repo['links']['self'][0]['href'] if not redact_names_and_urls else None
    default_branch_missing = False
    try:
        # default_branch is an uncached property, so each access issues its own
        # request. Read it once rather than twice.
        default_branch = api_repo.default_branch
        default_branch_name = default_branch['displayId'] if default_branch else ''
    except stashy.errors.NotFoundException:
        default_branch_name = ''
        default_branch_missing = True
    except (RetryError, ChunkedEncodingError) as e:
        logger.warning(
            f'Failed to fetch default branch for repo {repo["name"]}, defaulting to blank: {e}'
        )
        default_branch_name = ''

    try:
        branches = [
            {
                'name': (
                    b['displayId']
                    if not redact_names_and_urls
                    else _branch_redactor.redact_name(b['displayId'])
                ),
                'sha': b['latestCommit'],
            }
            for b in api_repo.paginate('/branches', params={'limit': BRANCH_PAGE_SIZE})
        ]
    except stashy.errors.NotFoundException:
        branches = []
        if default_branch_missing:
            # Both branch endpoints answered 404, so the repo is gone rather
            # than merely empty -- an empty but live repo answers 200 with no
            # values here. get_repos skips it, as it did back when the refetch
            # above was the thing that noticed.
            raise
    except (RetryError, ChunkedEncodingError) as e:
        logger.warning(
            f'Failed to fetch branches for repo {repo["name"]}, defaulting to blank: {e}'
        )
        branches = []

    return {
        'id': repo['id'],
        'name': name,
        'full_name': name,
        'url': url,
        'default_branch_name': default_branch_name,
        'branches': branches,
        'is_fork': 'origin' in repo,
        'project': _standardize_project(api_project, redact_names_and_urls),
    }


def _get_project_repos(project, project_key, include_repos, use_point_reads):
    """Yield the raw repo dicts of one Bitbucket Server project.

    With use_point_reads, each allowlist entry is fetched by name rather than
    paging the whole project, because that then costs fewer requests. A repo
    the project does not hold answers 404 and is skipped, as is one the agent
    cannot read: one bad entry must not end the run.
    """
    if use_point_reads:
        for repo_name in include_repos:
            try:
                yield project.repos[repo_name].get()
            except stashy.errors.NotFoundException:
                # Most entries belong to some other project, so a miss is routine.
                logger.debug(f'Repo "{repo_name}" is not in project {project_key}, skipping')
            except _REPO_LEVEL_API_ERRORS as e:
                # get_repos only guards the yield, so anything escaping here ends
                # repo discovery for every project still queued.
                logger.warning(
                    f'Could not fetch repo "{repo_name}" in project {project_key}, skipping: {e}'
                )
        return

    yield from project.repos.paginate('', params={'limit': REPO_PAGE_SIZE})


@logging_helper.log_entry_exit(logger)
def get_repos(client, api_projects, include_repos, exclude_repos, redact_names_and_urls):
    logger.info(f'downloading bitbucket repositories... [!n]')

    filters = []
    if include_repos:
        filters.append(lambda r: r['name'].lower() in set([r.lower() for r in include_repos]))
    if exclude_repos:
        filters.append(lambda r: r['name'].lower() not in set([r.lower() for r in exclude_repos]))

    api_projects = list(api_projects)
    # An entry that is not slug-shaped may address no repo and would drop it
    # silently, so the whole run pages the listing instead.
    use_point_reads = (
        bool(include_repos)
        and len(include_repos) * len(api_projects) <= MAX_POINT_READS
        and all(_SLUG_SAFE_PATTERN.match(entry) for entry in include_repos)
    )

    for api_project in api_projects:
        project_key = api_project['key']
        project = client.projects[project_key]
        for repo in _get_project_repos(project, project_key, include_repos, use_point_reads):
            if all(filt(repo) for filt in filters):
                api_repo = project.repos[repo['name']]
                try:
                    yield (
                        ApiRepo(api_repo, repo),
                        _standardize_repo(api_project, api_repo, redact_names_and_urls, repo),
                    )
                except stashy.errors.NotFoundException as e:
                    logger.warning(f'WARN: Got NotFoundException fetching repo, skipping: {e}')
                    continue

    logger.info('✓')


def _standardize_commit(commit, repo, branch_name, strip_text_content, redact_names_and_urls):
    return {
        'hash': commit['id'],
        'commit_date': datetime_from_bitbucket_server_timestamp(commit['committerTimestamp']),
        'author': _standardize_user(commit['author']),
        'author_date': datetime_from_bitbucket_server_timestamp(commit['authorTimestamp']),
        'url': (
            repo['links']['self'][0]['href'].replace('browse', f'commits/{commit["id"]}')
            if not redact_names_and_urls
            else None
        ),
        'message': sanitize_text(commit.get('message'), strip_text_content),
        'is_merge': len(commit['parents']) > 1,
        'repo': _standardize_pr_repo(repo, redact_names_and_urls),
        'branch_name': (
            branch_name if not redact_names_and_urls else _branch_redactor.redact_name(branch_name)
        ),
    }


def _commits_for_repo(
    client,
    entry,
    included_branches,
    strip_text_content,
    server_git_instance_info,
    redact_names_and_urls,
    verbose,
    commit_lookback_days=31,
):
    """Yield one repo's standardized commits."""
    api_repo, repo = entry.resource, entry.data
    if verbose:
        logger.info(f"Beginning download of commits for repo {repo}")
    api_project = client.projects[repo['project']['key']]
    pull_since = pull_since_date_for_repo(
        server_git_instance_info,
        repo['project']['key'],
        repo['id'],
        'commits',
        commit_lookback_days,
    )

    # Determine branches to pull commits from for this repo. If no branches are explicitly
    # provided in a config, only pull from the repo's default branch.
    # We are working with the BBS api object rather than a StandardizedRepository here,
    # so we can not use get_branches_for_standardized_repo  as we do in bitbucket_cloud_adapter and gitlab_adapter.
    branches_to_process = [_get_default_branch_name(api_repo)]
    additional_branch_patterns = included_branches.get(repo['name'])

    if additional_branch_patterns:
        try:
            repo_branches = [
                b['displayId']
                for b in api_repo.paginate('/branches', params={'limit': BRANCH_PAGE_SIZE})
            ]
        except stashy.errors.NotFoundException as e:
            # The repo went away mid-run. Costs this repo its commits,
            # rather than ending the commits phase for every repo after it.
            logger.warning(
                f'WARN: Got NotFoundException listing branches for repo '
                f'{repo["name"]}, skipping: {e}'
            )
            return
        branches_to_process.extend(get_matching_branches(additional_branch_patterns, repo_branches))

    for branch in branches_to_process:
        try:
            if verbose:
                logger.info(f"Beginning download of commits for repo {repo['name']}.")
            commits = api_project.repos[repo['name']].commits(until=branch)

            for j, commit in enumerate(
                tqdm(commits, desc=f'downloading commits for {repo["name"]}', unit='commits'),
                start=1,
            ):
                with logging_helper.log_loop_iters('branch commit inside repo', j, 100):
                    if verbose:
                        tqdm.write(
                            f"[{datetime.now().isoformat()}] Getting {commit['id']} ({repo['name']})"
                        )
                    standardized_commit = _standardize_commit(
                        commit, repo, branch, strip_text_content, redact_names_and_urls
                    )
                    # commits are ordered newest to oldest
                    # if this is too old, we're done with this repo
                    if pull_since and standardized_commit['commit_date'] < pull_since:
                        break

                    yield standardized_commit

        except stashy.errors.NotFoundException as e:
            logger.warning(f'WARN: Got NotFoundException for branch \"{branch}\": {e}. Skipping...')


def get_commits_for_included_branches(
    client,
    api_repos,
    included_branches,
    strip_text_content,
    server_git_instance_info,
    redact_names_and_urls,
    verbose,
    commit_lookback_days=31,
):
    for i, entry in enumerate(api_repos, start=1):
        repo = entry.data
        with logging_helper.log_loop_iters('repo for branch commits', i, 1):
            try:
                yield from _commits_for_repo(
                    client,
                    entry,
                    included_branches,
                    strip_text_content,
                    server_git_instance_info,
                    redact_names_and_urls,
                    verbose,
                    commit_lookback_days,
                )
            except _REPO_LEVEL_API_ERRORS as e:
                logger.warning(
                    f'WARN: {type(e).__name__} downloading commits for repo '
                    f'{repo["name"]}, skipping the rest of it: {e}'
                )


def _standardize_pr_repo(repo, redact_names_and_urls):
    normal_repo = {
        'id': repo['id'],
        'name': (
            repo['name'] if not redact_names_and_urls else _repo_redactor.redact_name(repo['name'])
        ),
    }

    if not redact_names_and_urls:
        if 'links' in repo:
            normal_repo['url'] = repo['links']['self'][0]['href']
        elif 'url' in repo:
            normal_repo['url'] = repo['url']

    return normal_repo


def _pull_requests_or_skip(api_repo, repo):
    """Yield a repo's pull requests, or nothing if the repo has gone away.

    pull_requests.all() pages lazily, so a repo deleted mid-run raises on its
    first page rather than when it is called. Unhandled that would end the whole
    PR download, so it is caught here and costs only the repo it happened to.
    """
    try:
        yield from api_repo.pull_requests.all(state='ALL', order='NEWEST')
    except stashy.errors.NotFoundException as e:
        logger.warning(
            f'WARN: Got NotFoundException listing PRs for repo {repo["name"]}, skipping: {e}'
        )


def _pull_requests_for_repo(
    client, entry, strip_text_content, server_git_instance_info, redact_names_and_urls, verbose
):
    """Yield one repo's standardized pull requests."""
    repo = entry.data
    if verbose:
        logger.info(f"Beginning download of PRs for repo {repo}")
    api_project = client.projects[repo['project']['key']]
    api_repo = api_project.repos[repo['name']]
    pull_since = pull_since_date_for_repo(
        server_git_instance_info, repo['project']['key'], repo['id'], 'prs'
    )
    if verbose:
        logger.info(f"Pulling pull requests starting at {pull_since} for repo {repo}")

    skipped_prs = 0
    ingested_window = already_ingested_pr_window(server_git_instance_info, repo['id'])
    already_ingested_prs = 0
    newest_yielded_update = None

    for pr in tqdm(
        _pull_requests_or_skip(api_repo, repo),
        desc=f'downloading PRs for {repo["name"]}',
        unit='prs',
    ):
        if verbose:
            tqdm.write(f"[{datetime.now().isoformat()}] Processing PR {pr['id']}")
        updated_at = datetime_from_bitbucket_server_timestamp(pr['updatedDate'])
        # PRs are ordered newest to oldest
        # if this is too old, we're done with this repo
        if pull_since and updated_at < pull_since:
            break

        # A PR inside the window is unchanged since Jellyfish ingested it, so it
        # costs no diff, activities or commits requests. The backend sets the head
        # repo's latest_pr_update_date_pulled to the newest updated_at in the
        # upload, so the upload must hold a PR from this repo at least as new as
        # each one skipped.
        if (
            ingested_window
            and ingested_window[0] <= updated_at <= ingested_window[1]
            and newest_yielded_update is not None
            and updated_at <= newest_yielded_update
        ):
            already_ingested_prs += 1
            continue

        api_pr = api_repo.pull_requests[pr['id']]

        try:
            pr_diffs = api_pr.diff().diffs
        except TypeError:
            additions, deletions, changed_files = None, None, None
        except stashy.errors.NotFoundException:
            additions, deletions, changed_files = None, None, None
        except RetryError:
            logger.warning(f"Could not retrieve diff data for PR {pr['id']} in repo {repo['name']}")
            additions, deletions, changed_files = None, None, None
        except ChunkedEncodingError as e:
            logger.warning(
                f'Got ChunkedEncodingError trying to retrieve diff data for PR {pr["id"]} in repo {repo["name"]}, error: {e}. Skipping.'
            )
            skipped_prs += 1
            continue
        except stashy.errors.GenericException:
            logger.info(
                f'Error retrieving diff data for PR {pr["id"]} in repo {repo["name"]}.  Skipping that PR...',
            )
            additions, deletions, changed_files = None, None, None
        except _REPO_LEVEL_API_ERRORS as e:
            # Notably a 401, which matches none of the handlers above. Unhandled it
            # reaches the repo-level guard and costs every PR left in this repo.
            logger.warning(
                f'WARN: {type(e).__name__} retrieving diff data for PR {pr["id"]} in repo '
                f'{repo["name"]}, continuing without it: {e}'
            )
            additions, deletions, changed_files = None, None, None
        else:
            additions, deletions, changed_files = 0, 0, 0

            for pr_diff in pr_diffs:
                changed_files += 1
                for hunk in pr_diff.hunks:
                    for segment in hunk['segments']:
                        if segment['type'] == 'ADDED':
                            additions += len(segment['lines'])
                        if segment['type'] == 'REMOVED':
                            deletions += len(segment['lines'])

        comments = []
        approvals = []
        merge_date = None
        merged_by = None

        activites = []
        for attempt in range(3):
            try:
                activites = sorted([a for a in api_pr.activities()], key=lambda x: x['createdDate'])
                break
            except ChunkedEncodingError as e:
                if attempt < 2:
                    logger.warning(
                        f'ChunkedEncodingError retrieving activities for PR {pr["id"]} in repo {repo["name"]}, '
                        f'retrying (attempt {attempt + 1}/3)...'
                    )
                    time.sleep(2**attempt)
                else:
                    logger.info(
                        f'Error retrieving activity data for PR {pr["id"]} in repo {repo["name"]} '
                        f'after 3 attempts. Assuming no comments, approvals, etc, and continuing...\n{e}',
                    )
            except (stashy.errors.GenericException, RetryError, MaxRetryError) as e:
                logger.info(
                    f'Error retrieving activity data for PR {pr["id"]} in repo {repo["name"]}.  Assuming no comments, approvals, etc, and continuing...\n{e}',
                )
                break
            except _REPO_LEVEL_API_ERRORS as e:
                # Same gap as the diff fetch above: a 401 here would skip the rest
                # of the repo rather than just this PR's comments and approvals.
                logger.warning(
                    f'WARN: {type(e).__name__} retrieving activity data for PR {pr["id"]} in '
                    f'repo {repo["name"]}, assuming no comments or approvals: {e}'
                )
                break

        for activity in activites:
            if activity['action'] == 'COMMENTED':
                comments.append(
                    {
                        'user': _standardize_user(activity['comment']['author']),
                        'body': sanitize_text(activity['comment']['text'], strip_text_content),
                        'created_at': datetime_from_bitbucket_server_timestamp(
                            activity['comment']['createdDate']
                        ),
                    }
                )
            elif activity['action'] in ('APPROVED', 'REVIEWED'):
                approvals.append(
                    {
                        'foreign_id': activity['id'],
                        'user': _standardize_user(activity['user']),
                        'review_state': activity['action'],
                    }
                )
            elif activity['action'] == 'MERGED':
                merge_date = datetime_from_bitbucket_server_timestamp(activity['createdDate'])
                merged_by = _standardize_user(activity['user'])

        closed_date = (
            datetime_from_bitbucket_server_timestamp(pr['closedDate'])
            if pr.get('closedDate')
            else None
        )

        commits = []
        for attempt in range(3):
            try:
                commits = [
                    _standardize_commit(
                        c,
                        repo,
                        pr['toRef']['displayId'],
                        strip_text_content,
                        redact_names_and_urls,
                    )
                    for c in tqdm(
                        api_pr.commits(),
                        f'downloading commits for PR {pr["id"]}',
                        leave=False,
                        unit='commits',
                    )
                ]
                break
            except ChunkedEncodingError as e:
                if attempt < 2:
                    logger.warning(
                        f'ChunkedEncodingError fetching commits for PR {pr["id"]} in repo {repo["name"]}, '
                        f'retrying (attempt {attempt + 1}/3)...'
                    )
                    time.sleep(2**attempt)
                else:
                    logger.warning(
                        f'Error fetching commits for PR {pr["id"]} in repo {repo["name"]} '
                        f'after 3 attempts: {e}'
                    )
            except stashy.errors.NotFoundException as e:
                logger.warning(
                    f'Error fetching commits for PR {pr["id"]} in repo {repo["name"]}: {e}'
                )
                break
            except (
                stashy.errors.GenericException,
                stashy.errors.AuthenticationException,
                RetryError,
                MaxRetryError,
            ) as e:
                # Very large PRs can make Bitbucket Server return 500s while paging
                # commits, and some PRs can return 401s; skip this PR's commits
                # rather than failing the whole download. Use repo['name']
                # rather than api_repo.get() so logging doesn't hit the server again.
                logger.warning(
                    f'Error fetching commits for PR {pr["id"]} in repo {repo["name"]}. '
                    f'Continuing without commits for this PR...\n{e}'
                )
                break

        standardized_pr = {
            'id': pr['id'],
            'author': _standardize_user(pr['author']['user']),
            'title': sanitize_text(pr['title'], strip_text_content),
            'body': sanitize_text(pr.get('description'), strip_text_content),
            'is_closed': pr['state'] != 'OPEN',
            'is_merged': pr['state'] == 'MERGED',
            'created_at': datetime_from_bitbucket_server_timestamp(pr['createdDate']),
            'updated_at': updated_at,
            'closed_date': closed_date,
            'url': (pr['links']['self'][0]['href'] if not redact_names_and_urls else None),
            'base_repo': _standardize_pr_repo(pr['toRef']['repository'], redact_names_and_urls),
            'base_branch': (
                pr['toRef']['displayId']
                if not redact_names_and_urls
                else _branch_redactor.redact_name(pr['toRef']['displayId'])
            ),
            'head_repo': _standardize_pr_repo(pr['fromRef']['repository'], redact_names_and_urls),
            'head_branch': (
                pr['fromRef']['displayId']
                if not redact_names_and_urls
                else _branch_redactor.redact_name(pr['fromRef']['displayId'])
            ),
            'additions': additions,
            'deletions': deletions,
            'changed_files': changed_files,
            'comments': comments,
            'approvals': approvals,
            'merge_date': merge_date,
            'merged_by': merged_by,
            'commits': commits,
            'merge_commit': None,
        }

        if pr['fromRef']['repository']['id'] == repo['id'] and (
            newest_yielded_update is None or updated_at > newest_yielded_update
        ):
            newest_yielded_update = updated_at
        yield standardized_pr

    if ingested_window and already_ingested_prs:
        # Per-repo detail for the log file, not the console.
        logger.debug(
            f'Skipped {already_ingested_prs} already ingested PRs in repo {repo["name"]} '
            f'(updated {ingested_window[0].isoformat()} to {ingested_window[1].isoformat()})'
        )

    if skipped_prs > 5:
        logger.warning(
            f'Skipped {skipped_prs} PRs in {repo["name"]}, there may be something bogus happening.',
        )


def get_pull_requests(
    client, api_repos, strip_text_content, server_git_instance_info, redact_names_and_urls, verbose
):
    for i, entry in enumerate(api_repos, start=1):
        repo = entry.data
        with logging_helper.log_loop_iters('repo for pull requests', i, 1):
            try:
                yield from _pull_requests_for_repo(
                    client,
                    entry,
                    strip_text_content,
                    server_git_instance_info,
                    redact_names_and_urls,
                    verbose,
                )
            except _REPO_LEVEL_API_ERRORS as e:
                # git_pull runs for hours. One repo's failure used to end the
                # phase, losing every repo queued behind it, so it costs only
                # itself now.
                logger.warning(
                    f'WARN: {type(e).__name__} downloading PRs for repo '
                    f'{repo["name"]}, skipping the rest of it: {e}'
                )


def _get_default_branch_name(api_repo):
    try:
        # default_branch is an uncached property, so each access issues its own
        # request. Read it once rather than twice.
        default_branch = api_repo.default_branch
        return default_branch['displayId'] if default_branch else ''
    except stashy.errors.NotFoundException:
        return ''
