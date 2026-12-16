#  This file is part of Mylar.
#
#  Provides a lightweight wrapper around the JDownloader2 local API (Settings > Advanced >
#  RemoteAPI: Deprecated API, default port 3128) so GetComics links can be handed off for
#  downloading.

import json
import os
import re
from typing import Any, Dict, List, Optional

import requests

import mylar
from mylar import db, helpers, logger

COMIC_EXTENSIONS = ('.cbz', '.cbr', '.cb7', '.pdf', '.zip', '.rar', '.7z', '.epub')
PARTIAL_EXTENSIONS = ('.part', '.tmp', '.crdownload')
# jobUUIDs per queryLinks request - keeps the GET url a sane length when many jobs are pending
QUERY_CHUNK = 100
# JD2's status text is localised, but a host's rate-limit response still carries the HTTP code
_RATE_LIMITED_RE = re.compile(r'\b429\b|rate.?limit', re.I)


def is_rate_limited(status: Any) -> bool:
    return bool(status) and _RATE_LIMITED_RE.search(str(status)) is not None


def job_uuids(job_id: Any) -> List[Any]:
    """The JD2 jobUUIDs behind a stored job id. One link can expand into several JD2 jobs, so a
    job id may be a list, a comma separated string, or (rows written by older builds) a str(list)."""
    parts = job_id if isinstance(job_id, (list, tuple)) else re.split(r'[\s,\[\]]+', str(job_id or ''))
    uuids = []
    for part in (str(p).strip().strip('"\'') for p in parts):
        if part:
            uuids.append(int(part) if part.isdigit() else part)
    return uuids


def format_job_id(job_id: Any) -> str:
    return ','.join(str(u) for u in job_uuids(job_id))


def package_folder(item: Dict[str, Any]) -> str:
    """Folder name JD2 is told to download a package into (relative to the destination root)."""
    series = helpers.filesafe(str(item.get('series') or 'Unknown'))
    return '%s (%s) - %s' % (series, item.get('year'), item.get('id') or item.get('ID'))


def local_package_path(item: Dict[str, Any]) -> Optional[str]:
    """Where Mylar can find the package folder (JD2_LOCAL_DIR maps JD2's path when it runs elsewhere)."""
    root = getattr(mylar.CONFIG, 'JD2_LOCAL_DIR', None) or getattr(mylar.CONFIG, 'JD2_DEST_DIR', None)
    if not root:
        return None
    return os.path.join(root, package_folder(item))


def downloaded_files(folder: Optional[str]) -> List[str]:
    """Completed comic files in a package folder (empty while anything is still partial)."""
    if not folder or not os.path.isdir(folder):
        return []
    found = []
    for root, _dirs, files in os.walk(folder):
        for name in files:
            lower = name.lower()
            if lower.endswith(PARTIAL_EXTENSIONS):
                return []
            if lower.endswith(COMIC_EXTENSIONS):
                found.append(os.path.join(root, name))
    return found


class JDownloader2(object):
    """Helper for submitting links to JDownloader2 and polling their progress."""

    LINKGRABBER_ENDPOINT = 'linkgrabberv2/addLinks'
    LINKGRABBER_QUERY_ENDPOINT = 'linkgrabberv2/queryLinks'
    LINKGRABBER_REMOVE_ENDPOINT = 'linkgrabberv2/removeLinks'
    DOWNLOADS_ENDPOINT = 'downloadsV2/queryLinks'
    DOWNLOADS_REMOVE_ENDPOINT = 'downloadsV2/removeLinks'

    def __init__(self, base_url: Optional[str] = None, timeout: int = 30, session: Optional[requests.Session] = None):
        self.base_url = (base_url or mylar.CONFIG.JD2_URL or '').rstrip('/')
        if not self.base_url:
            raise ValueError('JD2 URL is not configured')
        self.timeout = timeout
        self.session = session or requests.Session()
        self.destination_root = mylar.CONFIG.JD2_DEST_DIR

    def _url(self, endpoint: str) -> str:
        return f"{self.base_url}/{endpoint.lstrip('/')}"

    def _get(self, endpoint: str, params: Any) -> Any:
        resp = self.session.get(self._url(endpoint), params=params, timeout=self.timeout)
        resp.raise_for_status()
        try:
            payload = resp.json()
        except ValueError:
            raise ValueError('JD2 returned a non-JSON response from %s' % endpoint)
        if isinstance(payload, dict) and 'data' in payload:
            return payload['data']
        return payload

    def submit(self, link: str, package_name: str, record_id: Optional[str] = None, item: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Submit a single link to JD2 and return the assigned job id."""
        query = {
            'assignJobID': True,
            'autostart': True,
            'links': link,
            'packageName': package_name,
            # make sure our destination/package name win over any packagizer rules the user has
            'overwritePackagizerRules': True,
        }
        if self.destination_root:
            query['destinationFolder'] = os.path.join(self.destination_root, package_folder(item or {'series': package_name, 'id': record_id}))
        try:
            data = self._get(self.LINKGRABBER_ENDPOINT, {'query': json.dumps(query)})
        except Exception as err:
            logger.error('[JD2] Failed to submit %s (%s): %s' % (package_name, link, err))
            return {'status': False, 'jobid': None, 'error': str(err)}

        job_id = None
        if isinstance(data, dict):
            job_id = data.get('id') or data.get('jobID')
        job_id = format_job_id(job_id) if job_id is not None else None
        if not job_id:
            logger.error('[JD2] No job id returned for %s (response: %s)' % (package_name, data))
            return {'status': False, 'jobid': None, 'error': 'no job id returned (response: %s)' % (data,)}

        if record_id:
            try:
                db.DBConnection().upsert(
                    'ddl_info',
                    {'jd2_job_id': job_id, 'status': 'Queued', 'updated_date': helpers.now('%Y-%m-%d %H:%M')},
                    {'id': record_id},
                )
            except Exception as err:
                logger.error('[JD2] Unable to update database for job id %s for record %s: %s' % (job_id, record_id, err))
                return {'status': False, 'jobid': None, 'error': str(err)}

        return {'status': True, 'jobid': job_id, 'payload': data}

    def download_links(self, uuids: List[Any]) -> List[Dict[str, Any]]:
        """Links in the download list belonging to the given jobUUIDs."""
        query = {
            'jobUUIDs': list(uuids),
            'jobUUID': True,
            'name': True,
            'status': True,
            'finished': True,
            'running': True,
            'enabled': True,
            'skipped': True,
            'bytesLoaded': True,
            'bytesTotal': True,
            'extractionStatus': True,
            'advancedStatus': True,
            'host': True,
            'maxResults': 1000,
            'startAt': 0,
        }
        data = self._get(self.DOWNLOADS_ENDPOINT, {'queryParams': json.dumps(query)})
        return data if isinstance(data, list) else []

    def linkgrabber_links(self, uuids: List[Any]) -> List[Dict[str, Any]]:
        """Links still sitting in the linkgrabber (being checked, or offline)."""
        query = {
            'jobUUIDs': list(uuids),
            'jobUUID': True,
            'name': True,
            'availability': True,
            'status': True,
            'maxResults': 1000,
            'startAt': 0,
        }
        data = self._get(self.LINKGRABBER_QUERY_ENDPOINT, {'queryParams': json.dumps(query)})
        return data if isinstance(data, list) else []

    @staticmethod
    def _group(job_ids: List[str], fetch) -> Dict[str, List[Dict[str, Any]]]:
        """Fetch links for several jobs in one request, falling back to one request per job
        if this JD2 build doesn't echo jobUUID back on each link."""
        grouped = {j: [] for j in job_ids}
        owner = {str(u): jid for jid in job_ids for u in job_uuids(jid)}
        uuids = [u for jid in job_ids for u in job_uuids(jid)]
        links = []
        for start in range(0, len(uuids), QUERY_CHUNK):
            links.extend(fetch(uuids[start:start + QUERY_CHUNK]))
        if all(link.get('jobUUID') is not None for link in links):
            for link in links:
                jid = owner.get(str(link.get('jobUUID')))
                if jid is not None:
                    grouped[jid].append(link)
            return grouped
        if len(job_ids) == 1:
            grouped[job_ids[0]] = links
            return grouped
        for jid in job_ids:
            grouped[jid] = fetch(job_uuids(jid))
        return grouped

    # extraction ids JD2 reports while an archive is still waiting for / being extracted. IDLE is left out on
    # purpose: with auto-extract off a finished archive stays IDLE forever and would never be picked up.
    ACTIVE_EXTRACTION = {'RUNNING', 'QUEUED'}
    # non-ERROR* extraction ids that still mean the extraction failed (JD2 itself spells one ERRROR_FILE_NOT_FOUND)
    FAILED_EXTRACTION = {'FAILED', 'FILE_NOT_FOUND', 'NOT_ENOUGH_SPACE'}

    @staticmethod
    def _advanced_id(link: Dict[str, Any], name: str) -> str:
        status = (link.get('advancedStatus') or {}).get(name) or {}
        return str(status.get('id') or '').upper() if isinstance(status, dict) else ''

    @classmethod
    def _extraction_id(cls, link: Dict[str, Any]) -> str:
        return cls._advanced_id(link, 'ExtractionStatus') or str(link.get('extractionStatus') or '').upper()

    @classmethod
    def _extraction_failed(cls, extraction: str) -> bool:
        return extraction.startswith('ERR') or extraction in cls.FAILED_EXTRACTION

    @classmethod
    def _link_failed(cls, link: Dict[str, Any]) -> bool:
        """JD2 has given up on this link (offline, plugin defect, or a FAILED* final state)."""
        final_state = cls._advanced_id(link, 'FinalLinkState')
        return final_state.startswith('FAILED') or final_state in {'OFFLINE', 'PLUGIN_DEFECT'}

    def job_states(self, job_ids: List[str]) -> Dict[str, Dict[str, Any]]:
        """Summarise every job in one round trip per list.

        Returns {job_id: {'state': ..., 'name': ..., 'bytesLoaded': ..., 'bytesTotal': ..., 'detail': ...}}
        where state is one of finished / failed / downloading / waiting / linkgrabber / missing.
        Decisions use JD2's boolean / enum fields rather than its (localised) status text.
        """
        job_ids = [format_job_id(j) for j in job_ids if job_uuids(j)]
        if not job_ids:
            return {}
        by_job = self._group(job_ids, self.download_links)
        missing = [j for j, links in by_job.items() if not links]
        grabber = self._group(missing, self.linkgrabber_links) if missing else {}

        states = {}
        for jid in job_ids:
            links = [l for l in by_job[jid] if not l.get('skipped')]
            if by_job[jid] and not links:
                states[jid] = {'state': 'failed', 'detail': 'all links skipped'}
                continue
            if links:
                loaded = sum(int(l.get('bytesLoaded') or 0) for l in links)
                total = sum(int(l.get('bytesTotal') or 0) for l in links)
                name = links[0].get('name')
                extraction = [self._extraction_id(l) for l in links]
                failed_links = [l for l in links if self._link_failed(l)]
                if any(self._extraction_failed(e) for e in extraction):
                    state, detail = 'failed', 'extraction %s' % ', '.join(e for e in extraction if self._extraction_failed(e))
                elif len(failed_links) == len(links):
                    # every link is dead - fail now rather than waiting for the stall timeout
                    state, detail = 'failed', 'link %s' % ', '.join(sorted({self._advanced_id(l, 'FinalLinkState') for l in failed_links}))
                elif all(l.get('finished') for l in links) and not any(e in self.ACTIVE_EXTRACTION for e in extraction):
                    state, detail = 'finished', None
                elif any(l.get('running') for l in links):
                    state, detail = 'downloading', None
                else:
                    state, detail = 'waiting', links[0].get('status')
                states[jid] = {'state': state, 'name': name, 'bytesLoaded': loaded, 'bytesTotal': total, 'detail': detail,
                               'rate_limited': state != 'finished' and any(is_rate_limited(l.get('status')) for l in links)}
                continue
            if grabber.get(jid):
                offline = [l for l in grabber[jid] if str(l.get('availability') or '').upper() == 'OFFLINE']
                if offline and len(offline) == len(grabber[jid]):
                    states[jid] = {'state': 'failed', 'detail': 'link offline'}
                else:
                    states[jid] = {'state': 'linkgrabber', 'name': grabber[jid][0].get('name')}
                continue
            states[jid] = {'state': 'missing'}
        return states

    def remove_job(self, job_id: Any) -> int:
        """Remove a job's links from both the download list and the linkgrabber, so a job Mylar has
        given up on stops retrying (and hammering a rate-limited host) or cluttering the linkgrabber.
        Returns the number of links removed."""
        uuids = job_uuids(job_id)
        if not uuids:
            return 0
        removed = 0
        for fetch, endpoint in ((self.download_links, self.DOWNLOADS_REMOVE_ENDPOINT),
                                (self.linkgrabber_links, self.LINKGRABBER_REMOVE_ENDPOINT)):
            wanted = {str(u) for u in uuids}
            # only trust jobUUID filtering when JD2 echoes it back - never remove someone else's links
            link_ids = [l['uuid'] for l in fetch(uuids) if l.get('uuid') is not None and str(l.get('jobUUID')) in wanted]
            if link_ids:
                self._get(endpoint, [('linkIds', json.dumps(link_ids)), ('packageIds', '[]')])
                removed += len(link_ids)
        return removed
