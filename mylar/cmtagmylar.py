# This script was initially based from Manders2600 Script with the use of the awesome ComicTagger.
# Modified, so Mylar just can pass in relevant information instead of querying CV for it to do it's magic.
#
# ComicTagger is an installed dependency (1.6.x, see requirements.txt) run through the
# comictagger.py launcher in PROG_DIR. Behaviour the old bundled fork provided that 1.6
# lacks is restored here: StoryArcNumber (reading order), Mylar's story arc taking
# precedence over ComicVine's, and the CVDB notes format. See apply_comicinfo_overrides().

import os
import sys
import re
import json
import shutil
import tempfile
import time
import zipfile
import zlib
import subprocess
import xml.etree.ElementTree as ET
import mylar

from mylar import localtag, logger, notifiers, pdf2cbz


# seconds a single ComicTagger run may take (it queries ComicVine, which can stall)
CT_TIMEOUT = 15 * 60

# waits (seconds) before retrying a run that failed to reach ComicVine
CV_RETRY_DELAYS = (10, 30)

# time.time() of the last run refused by ComicVine (or a mirror) for exceeding its rate limit.
# The library retag watches this to pause instead of counting the issue as failed.
LAST_RATE_LIMITED = 0.0

# Mylar's tag-type settings -> ComicTagger 1.6 tag ids
TAG_TYPES = (
    ('CT_TAG_CR', 'cr', 'ComicRack tagging'),
    ('CT_TAG_CBL', 'cbi', 'ComicBookLover (CBI) tagging'),
)


# the files ComicTagger can read and convert - anything else (eg. a PDF) is filed untagged
TAGGABLE_EXTENSIONS = ('.cbz', '.cbr', '.cb7', '.cbt', '.zip', '.rar', '.7z')


def run(dirName, nzbName=None, issueid=None, comversion=None, manual=None, filename=None, module=None, manualmeta=False, readingorder=None, agerating=None, source=None):
    """Convert filename to cbz if needed and tag it. Returns the new path, or 'fail' / 'corrupt' /
    'file not found||name'.

    source: 'local' tags from mylar.db (no ComicVine call), 'comicvine' asks ComicVine through
    ComicTagger; None means the ct_tag_source setting.
    """
    if source is None:
        source = mylar.CONFIG.CT_TAG_SOURCE
    if module is None:
        module = ''
    module += '[META-TAGGER]'

    logger.fdebug(module + ' dirName:' + dirName)

    comictagger_cmd = os.path.join(mylar.CMTAGGER_PATH, 'comictagger.py')
    logger.fdebug('ComicTagger launcher location set to : ' + comictagger_cmd)

    logger.fdebug(module + ' Filename is : ' + filename)

    filepath = filename
    og_filepath = filepath
    try:
        filename = os.path.split(filename)[1]   # just the filename itself
    except Exception:
        logger.warn('Unable to detect filename within directory - I am aborting the tagging. You best check things out.')
        sendnotify("Error - Unable to detect filename within directory. Tagging aborted.", filename, module)
        return "fail"

    new_filepath = None
    new_folder = None
    if not filename.lower().endswith(TAGGABLE_EXTENSIONS):
        if filename.lower().endswith('.pdf') and os.path.isabs(og_filepath) and pdf2cbz.available():
            # turn the PDF into a cbz in the temporary folder - from there it's tagged and filed like any cbz
            try:
                new_folder = tempfile.mkdtemp(prefix='mylar_', dir=mylar.CONFIG.CACHE_DIR)
                os.chmod(new_folder, 0o777)
                filename = os.path.splitext(filename)[0] + '.cbz'
                new_filepath = os.path.join(new_folder, filename)
                copied, rendered = pdf2cbz.convert(og_filepath, new_filepath)
                logger.info('%s[PDF-TO-CBZ] Converted %s to cbz (%s pages copied as they were, %s rendered).'
                            % (module, os.path.basename(og_filepath), copied, rendered))
            except Exception as e:
                logger.warn('%s[PDF-TO-CBZ] Unable to convert %s (%s) - filing the PDF without tagging.' % (module, os.path.basename(og_filepath), e))
                if new_folder and os.path.isdir(new_folder):
                    shutil.rmtree(new_folder)
                return og_filepath
        else:
            # ComicTagger only reads comic archives. A PDF (or epub) used to come back as "file not found", which
            # stopped the file from ever being filed - file it as it is instead
            logger.info('%s %s is not a comic archive - filing it without tagging.' % (module, filename))
            return og_filepath if os.path.isabs(og_filepath) else 'fail'

    #make use of temporary file location in order to post-process this to ensure that things don't get hammered when converting
    try:
        logger.fdebug('Filepath: %s' %filepath)
        logger.fdebug('Filename: %s' %filename)
        if new_filepath is None:
            new_folder = tempfile.mkdtemp(prefix='mylar_', dir=mylar.CONFIG.CACHE_DIR) #prefix, suffix, dir
            os.chmod(new_folder, 0o777)
            logger.fdebug('New_Folder: %s' % new_folder)
            new_filepath = os.path.join(new_folder, filename)
            logger.fdebug('New_Filepath: %s' % new_filepath)
            shutil.copy(filepath, new_filepath)

        filepath = new_filepath
        original_perms = os.stat(filepath).st_mode
    except Exception as e:
        logger.warn('%s Unexpected Error: %s [%s]' % (module, sys.exc_info()[0], e))
        logger.warn(module + ' Unable to create temporary directory to perform meta-tagging. Processing without metatagging.')
        sendnotify("Error - Unable to create temporary directory to perform meta-tagging. Processing without metatagging.", filename, module)
        tidyup(og_filepath, new_filepath, new_folder, manualmeta)
        return "fail"

    comicpath = new_folder
    logger.fdebug(module + ' comicpath : ' + comicpath)
    logger.fdebug(module + ' Running the ComicTagger Add-on for Mylar')

    base_cmd = [sys.executable, comictagger_cmd, '--config', mylar.CONFIG.CT_SETTINGSPATH]
    api_key = _configured(mylar.CONFIG.COMICVINE_API)
    redact = [api_key] if api_key else []

    ct_version = ct_check_version(base_cmd)
    if ct_version is None:
        logger.warn('%s[WARNING] ComicTagger could not be started. Make sure it is installed: pip install -r requirements.txt' % module)
        tidyup(og_filepath, new_filepath, new_folder, manualmeta)
        return "fail"
    logger.fdebug('%s Using %s' % (module, ct_version))

    tag_types = [] if mylar.CONFIG.CBR2CBZ_ONLY else selected_tag_types(mylar.CONFIG)
    if not tag_types and not mylar.CONFIG.CBR2CBZ_ONLY:
        logger.warn(module + ' You have metatagging enabled, but you have not selected the type(s) of metadata to write. Please fix and re-run manually')
        tidyup(filepath, new_filepath, new_folder, manualmeta)
        return "fail"

    ## cbr -> cbz conversion (a no-op for files that are already zips) ##
    export_args = ['-e', '--json']
    if mylar.CONFIG.FILE_OPTS == 'move':
        export_args.append('--delete-original')
    logger.fdebug('%s Converting to cbz (if required): %s' % (module, filepath))
    res = run_ct(base_cmd + export_args + [filepath], module, redact)
    if res is None:
        sendnotify('Error - ComicTagger timed out.', filename, module)
        tidyup(og_filepath, new_filepath, new_folder, manualmeta)
        return 'fail'
    result, out, err = res
    if result is None or result.get('status') == 'read_failure':
        tidyup(og_filepath, new_filepath, new_folder, manualmeta)
        if result is not None or 'not a comic archive' in err or 'Cannot find' in err:
            logger.warn('%s[COMIC-TAGGER] Unable to read file as a comic archive: %s' % (module, filename))
            return 'file not found||%s' % filename
        cbz_message = 'Failed to convert cbr to cbz - check permissions on folder %s and/or the location where Mylar is trying to tag the files from.' % mylar.CONFIG.CACHE_DIR
        logger.warn('%s[COMIC-TAGGER][CBR-TO-CBZ]%s' % (module, cbz_message))
        sendnotify('Error - %s' % (cbz_message), filename, module)
        return 'fail'

    if result.get('renamed_path'):
        exported = result['renamed_path']
        if not os.path.isfile(exported):
            # CT reports the export as a success even when the rar could not be read
            logger.warn('%s[COMIC-TAGGER][CBR-TO-CBZ] Conversion failed, the archive appears to be corrupt: %s' % (module, filename))
            logger.fdebug('%s ComicTagger output: %s' % (module, err))
            tidyup(og_filepath, new_filepath, new_folder, manualmeta)
            return 'corrupt'
        filepath = exported
        tmpf = os.path.basename(exported)
        if filename.lower() != tmpf.lower() and re.search(r' \(\d+\)\.cbz$', tmpf):
            # CT picked a unique name because the target already existed - put the intended name back
            wanted = os.path.join(comicpath, os.path.splitext(filename)[0] + '.cbz')
            logger.fdebug('New filename [%s] is named incorrectly due to duplication during metatagging - Making sure it\'s named correctly [%s].' % (tmpf, os.path.basename(wanted)))
            try:
                os.replace(filepath, wanted)
                filepath = wanted
            except OSError:
                logger.warn('%s unable to rename file to accomodate metatagging cbz to the same filename' % module)
        logger.fdebug('%s[COMIC-TAGGER][CBR-TO-CBZ] New filename: %s' % (module, filepath))
    else:
        logger.fdebug('%s[COMIC-TAGGER] File is already a zip archive, no conversion needed: %s' % (module, filename))

    if mylar.CONFIG.CBR2CBZ_ONLY:
        logger.fdebug(module + ' CBR2CBZ Conversion only.')
        return filepath

    ## tagging ##
    metadata, story_arcs, arc_numbers = build_metadata(comversion, readingorder, agerating, mylar.CONFIG)
    skip_existing = filename.lower().endswith('.cbz') and not mylar.CONFIG.CT_CBZ_OVERWRITE
    if skip_existing:
        logger.fdebug(module + ' Will NOT modify existing tag blocks even if they exist already.')
    else:
        logger.fdebug(module + ' Will modify existing tag blocks even if it exists.')

    # one run writes every tag type (one ComicVine lookup). When existing tags must be kept,
    # run each type separately so an existing block of one type doesn't block the others.
    batches = [[t] for t in tag_types] if skip_existing and len(tag_types) > 1 else [tag_types]
    written = []

    # Tag from mylar.db: no ComicVine call. ComicTagger is only asked when the issue isn't in the
    # database, when ComicRack tags aren't wanted, or when ct_tag_source is 'comicvine'.
    if source == 'local' and issueid is not None and any(t == 'cr' for t, _ in tag_types):
        fields = local_fields(issueid, metadata, module)
        if fields is None:
            logger.info('%s IssueID %s is not in the database - asking ComicVine for the tag instead.' % (module, issueid))
        else:
            res = write_local_tag(filepath, fields, skip_existing, module)
            if res == 'fail':
                sendnotify('Error - unable to write the tag from the database.', filename, module)
                tidyup(og_filepath, new_filepath, new_folder, manualmeta)
                return 'fail'
            if res == 'tagged':
                written.append('cr')
            if any(t != 'cr' for t, _ in tag_types):
                logger.info('%s ComicBookLover (CBI) tags need ComicVine and are not written when tagging from the database.' % module)
            batches = []

    for batch in batches:
        tagdisp = ', '.join(disp for _, disp in batch)
        logger.info('%s %s meta-tagging processing started.' % (module, tagdisp))
        args = build_tag_args(filepath, [t for t, _ in batch], metadata, issueid, skip_existing, mylar.CONFIG)
        res = run_ct_retrying(base_cmd + args, module, redact)
        if res is None:
            sendnotify('Error - ComicTagger timed out.', filename, module)
            tidyup(og_filepath, new_filepath, new_folder, manualmeta)
            return 'fail'
        result, out, err = res
        status = result.get('status') if result else None
        if status == 'success':
            logger.info('%s[COMIC-TAGGER] Successfully wrote %s [%s]' % (module, tagdisp, filepath))
            written.extend(t for t, _ in batch)
        elif status == 'existing_tags':
            logger.info('%s[COMIC-TAGGER] %s already present and overwriting is disabled - left unchanged [%s]' % (module, tagdisp, filepath))
        else:
            message = describe_failure(result, err)
            # ComicVine couldn't be reached (or refused: rate limit) - a tag from the database beats none
            fields = local_fields(issueid, metadata, module) if status == 'fetch_data_failure' and issueid is not None else None
            if fields is not None and any(t == 'cr' for t, _ in batch):
                logger.warn('%s[COMIC-TAGGER] %s - tagging from the database instead.' % (module, message))
                res = write_local_tag(filepath, fields, skip_existing, module)
                if res != 'fail':
                    if res == 'tagged':
                        written.append('cr')
                    continue
            logger.warn('%s[COMIC-TAGGER][UNKNOWN-ERROR-DURING-METATAGGING] %s' % (module, message))
            sendnotify('Error - %s' % (message), filename, module)
            tidyup(og_filepath, new_filepath, new_folder, manualmeta)
            return 'fail'

    if 'cr' in written:
        try:
            if apply_comicinfo_overrides(filepath, story_arcs=story_arcs, story_arc_numbers=arc_numbers, notes_format=mylar.CONFIG.CT_NOTES_FORMAT):
                logger.fdebug('%s Applied Mylar ComicInfo additions (story arc / reading order / notes format).' % module)
        except Exception as e:
            logger.warn('%s Tagged, but unable to add reading order / notes format to ComicInfo.xml: %s' % (module, e))

    # ComicTagger rewrites the archive, so restore the original permissions
    try:
        os.chmod(filepath, original_perms)
    except OSError as e:
        logger.fdebug('%s Unable to restore permissions on %s: %s' % (module, filepath, e))

    return filepath


def local_fields(issueid, metadata, module=''):
    """The tag fields for issueid from mylar.db (see localtag), with the volume and age rating
    Mylar's settings give (metadata is build_metadata()'s JSON). None if the issue isn't there."""
    md = json.loads(metadata) if metadata else {}
    try:
        return localtag.issue_fields(issueid, volume=md.get('volume'), agerating=md.get('maturity_rating'))
    except Exception as e:
        logger.warn('%s Unable to read IssueID %s from the database: %s' % (module, issueid, e))
        return None


def write_local_tag(filepath, fields, skip_existing, module=''):
    """Write ComicInfo.xml from fields. Returns 'tagged', 'existing_tags' or 'fail'."""
    try:
        res = localtag.tag_file(filepath, fields, notes_format=mylar.CONFIG.CT_NOTES_FORMAT, keep_existing=skip_existing)
    except (zipfile.BadZipFile, OSError, ET.ParseError, EOFError, zlib.error) as e:
        logger.warn('%s[LOCAL-TAGGER] Unable to tag %s from the database: %s' % (module, os.path.basename(filepath), e))
        return 'fail'
    if res == 'existing_tags':
        logger.info('%s[LOCAL-TAGGER] ComicRack tagging already present and overwriting is disabled - left unchanged [%s]' % (module, filepath))
    else:
        logger.info('%s[LOCAL-TAGGER] Wrote ComicRack tagging from the database (no ComicVine call) [%s]' % (module, filepath))
    return res


def _configured(value):
    if value is None:
        return None
    value = str(value).strip()
    if value in ('', 'None'):
        return None
    return value


def selected_tag_types(config):
    return [(tag_id, disp) for setting, tag_id, disp in TAG_TYPES if getattr(config, setting, False)]


def build_metadata(comversion, readingorder, agerating, config):
    """Build the ComicTagger -m value plus the story arc data that Mylar writes itself.

    Returns (metadata_string_or_None, story_arcs, story_arc_numbers).
    """
    md = {}

    if config.CMTAG_VOLUME:
        if config.CMTAG_START_YEAR_AS_VOLUME:
            pass  # comversion is already the start year
        elif config.SETDEFAULTVOLUME:
            if comversion in (None, '', 'None'):
                comversion = '1'
            comversion = re.sub('[^0-9]', '', str(comversion)).strip()
        elif comversion in (None, '', 'None'):
            comversion = None
        else:
            comversion = re.sub('[^0-9]', '', str(comversion)).strip()
        if comversion not in (None, '', 'None'):
            vol = re.sub('[^0-9]', '', str(comversion))
            if vol:
                md['volume'] = int(vol)

    story_arcs = []
    arc_numbers = []
    if isinstance(readingorder, (list, tuple)):
        for arc, order in readingorder:
            if arc in (None, ''):
                continue
            story_arcs.append(str(arc))
            arc_numbers.append('' if order is None else str(order))
    elif readingorder not in (None, '', 'None'):
        arc_numbers.append(str(readingorder))

    if story_arcs:
        md['story_arcs'] = story_arcs

    if agerating not in (None, '', 'None'):
        md['maturity_rating'] = str(agerating)

    # JSON is valid YAML flow syntax, and handles all quoting/escaping
    return (json.dumps(md) if md else None), story_arcs, arc_numbers


def build_tag_args(filepath, tag_ids, metadata, issueid, skip_existing, config):
    args = ['-s', '--json', '--tags-write', ','.join(tag_ids)]
    if metadata:
        args += ['-m', metadata]
    if skip_existing:
        args.append('--skip-existing-tags')
    if issueid is None:
        args += ['-f', '-o']
    else:
        args += ['-o', '--id', str(issueid)]

    api_key = _configured(config.COMICVINE_API)
    if api_key:
        args += ['--comicvine-key', api_key]
    api_url = _configured(getattr(config, 'COMICVINE_URL', None))
    if api_url:
        args += ['--comicvine-url', api_url.rstrip('/') + '/']

    args.append(filepath)
    return args


def ct_check_version(base_cmd):
    # CT 1.6 prints the version banner to stderr and exits 1, so match the banner instead
    try:
        out = subprocess.run(base_cmd + ['--version'], capture_output=True, text=True, timeout=120)
    except (subprocess.TimeoutExpired, OSError):
        return None
    match = re.search(r'ComicTagger (\S+?):', (out.stdout or '') + (out.stderr or ''))
    return 'ComicTagger %s' % match.group(1) if match else None


def run_ct(cmd, module, redact):
    """Run ComicTagger. Returns (last JSON result or None, stdout, stderr), or None on timeout."""
    logger.fdebug('%s Executing command: %s' % (module, redacted(cmd, redact)))
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        out, err = p.communicate(timeout=CT_TIMEOUT)
    except subprocess.TimeoutExpired:
        # a stalled ComicVine lookup must not hold up post-processing indefinitely
        p.kill()
        p.communicate()
        logger.warn('%s[COMIC-TAGGER] Timed out after %s seconds - processing without metatagging.' % (module, CT_TIMEOUT))
        return None
    results = parse_ct_json(out)
    if err and err.strip():
        logger.fdebug('%s[COMIC-TAGGER] %s' % (module, redacted_text(err.strip(), redact)))
    if not results:
        logger.warn('%s[COMIC-TAGGER] No result returned (exit code %s): %s' % (module, p.returncode, redacted_text((err or out or '').strip()[-1000:], redact)))
    return (results[-1] if results else None), out, err or ''


def run_ct_retrying(cmd, module, redact, delays=None):
    """run_ct(), retried when ComicVine couldn't be reached.

    CT reports dropped connections, timeouts and server errors as fetch_data_failure
    and doesn't retry them itself. Match failures and write errors aren't retried.
    """
    global LAST_RATE_LIMITED
    if delays is None:
        delays = CV_RETRY_DELAYS
    for attempt, delay in enumerate([0] + list(delays)):
        if delay:
            logger.info('%s[COMIC-TAGGER] Could not retrieve data from ComicVine - retrying in %s seconds (retry %s of %s).' % (module, delay, attempt, len(delays)))
            time.sleep(delay)
        res = run_ct(cmd, module, redact)
        if res is None or res[0] is None or res[0].get('status') != 'fetch_data_failure':
            return res
        if is_rate_limited(res[0], res[2]):
            # CT already waited ~40s on the limit itself; a short retry won't help
            LAST_RATE_LIMITED = time.time()
            logger.warn('%s[COMIC-TAGGER] ComicVine rate limit reached (%s).' % (module, mylar.CONFIG.COMICVINE_URL))
            return res
    return res


def is_rate_limited(result, err):
    """True when CT gave up because ComicVine (or a mirror) answered 420/429 rate limit."""
    return bool(result) and result.get('status') == 'fetch_data_failure' and 'rate limit' in (err or '').lower()


def parse_ct_json(text):
    """ComicTagger --json prints one JSON object per file; return them all."""
    results = []
    if not text:
        return results
    decoder = json.JSONDecoder()
    pos = 0
    while True:
        start = text.find('{', pos)
        if start == -1:
            break
        try:
            obj, end = decoder.raw_decode(text, start)
        except ValueError:
            pos = start + 1
            continue
        if isinstance(obj, dict) and 'status' in obj:
            results.append(obj)
        pos = end
    return results


def describe_failure(result, err):
    if result is None:
        tail = (err or '').strip().splitlines()
        return 'ComicTagger failed: %s' % (tail[-1] if tail else 'no output')
    status = result.get('status')
    match = result.get('match_status')
    if status == 'match_failure':
        return {
            'no_match': 'No match found on ComicVine',
            'multiple_match': 'Multiple possible matches found on ComicVine',
            'low_confidence_match': 'Only a low-confidence match was found on ComicVine',
        }.get(match, 'Unable to match the issue on ComicVine')
    if status == 'fetch_data_failure':
        if is_rate_limited(result, err):
            return 'ComicVine rate limit reached - unable to retrieve issue details'
        return 'Unable to retrieve issue details from ComicVine'
    if status in ('write_failure', 'write_permission_failure'):
        return 'Unable to write metadata to the archive'
    return 'ComicTagger returned status: %s' % status


def redacted(cmd, secrets):
    return redacted_text(' '.join(str(c) for c in cmd), secrets)


def redacted_text(text, secrets):
    for s in secrets:
        if s:
            text = text.replace(s, 'REDACTED')
    return text


def tagged_by_current_comictagger(path):
    """True if the archive's ComicInfo.xml notes say it was tagged by ComicTagger 1.6+.

    Used to skip already-done files when (re)tagging a whole library, so the run can resume.
    """
    try:
        if not zipfile.is_zipfile(path):
            return False
        with zipfile.ZipFile(path) as zf:
            name = next((n for n in zf.namelist() if n.lower() == 'comicinfo.xml'), None)
            if name is None:
                return False
            notes = ET.fromstring(zf.read(name)).findtext('Notes') or ''
    except (OSError, zipfile.BadZipFile, ET.ParseError):
        return False
    match = re.search(r'Tagged with ComicTagger (\d+)\.(\d+)', notes)
    return bool(match) and (int(match.group(1)), int(match.group(2))) >= (1, 6)


def apply_comicinfo_overrides(path, story_arcs=None, story_arc_numbers=None, notes_format='Issue ID'):
    """Write the ComicInfo.xml fields ComicTagger 1.6 can't set for Mylar.

    - StoryArc: Mylar's arcs win over ComicVine's (the old bundled fork did this).
    - StoryArcNumber: the reading order within each arc (1.6 has no such field).
    - Notes: rewrite "[Issue ID n]" as "[CVDBn]" when the CVDB format is selected.

    Returns True if the archive was changed.
    """
    if not zipfile.is_zipfile(path):
        return False
    with zipfile.ZipFile(path) as zf:
        name = next((n for n in zf.namelist() if n.lower() == 'comicinfo.xml'), None)
        if name is None:
            return False
        raw = zf.read(name)

    ET.register_namespace('xsi', 'http://www.w3.org/2001/XMLSchema-instance')
    ET.register_namespace('xsd', 'http://www.w3.org/2001/XMLSchema')
    root = ET.fromstring(raw)
    changed = False

    def set_text(tag, value, after=None):
        nonlocal changed
        el = root.find(tag)
        if el is None:
            el = ET.Element(tag)
            anchor = root.find(after) if after else None
            if anchor is not None:
                root.insert(list(root).index(anchor) + 1, el)
            else:
                root.append(el)
        if el.text != value:
            el.text = value
            changed = True

    if story_arcs:
        set_text('StoryArc', ','.join(story_arcs), after='Notes')
    if story_arc_numbers and any(story_arc_numbers):
        set_text('StoryArcNumber', ','.join(story_arc_numbers), after='StoryArc')
    if notes_format == 'CVDB':
        notes = root.find('Notes')
        if notes is not None and notes.text:
            new = re.sub(r'\[Issue ID (\d+)\]', r'[CVDB\1]', notes.text)
            if new != notes.text:
                notes.text = new
                changed = True

    if not changed:
        return False

    ET.indent(root, space='  ')
    xml = ET.tostring(root, encoding='utf-8', xml_declaration=True)
    _replace_zip_member(path, name, xml)
    return True


def _replace_zip_member(path, name, data):
    """Rewrite the zip with one member's contents replaced, keeping everything else
    (entry order, compression, timestamps and the archive comment, which holds CBI tags)."""
    tmp = path + '.mylartmp'
    try:
        with zipfile.ZipFile(path) as src, zipfile.ZipFile(tmp, 'w') as dst:
            dst.comment = src.comment
            for info in src.infolist():
                payload = data if info.filename == name else src.read(info.filename)
                dst.writestr(info, payload, compress_type=info.compress_type)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def tidyup(filepath, new_filepath, new_folder, manualmeta):
   if all([new_filepath is not None, new_folder is not None]):
        if mylar.CONFIG.FILE_OPTS == 'copy' and manualmeta == False:
            if all([os.path.exists(new_folder), os.path.isfile(filepath)]):
                shutil.rmtree(new_folder)
            elif os.path.exists(new_filepath) and not os.path.exists(filepath):
                shutil.move(new_filepath, filepath + '.BAD')
        else:
            if os.path.exists(new_filepath) and not os.path.exists(filepath):
                shutil.move(new_filepath, filepath + '.BAD')
            if all([os.path.exists(new_folder), os.path.isfile(filepath)]):
                shutil.rmtree(new_folder)

def sendnotify(message, filename, module):

    prline = filename

    prline2 = 'Mylar metatagging error: ' + message + ' File: ' + prline

    try:
        if mylar.CONFIG.PROWL_ENABLED:
            pushmessage = prline
            prowl = notifiers.PROWL()
            prowl.notify(pushmessage, "Mylar metatagging error: ", module=module)

        if mylar.CONFIG.PUSHOVER_ENABLED:
            pushover = notifiers.PUSHOVER()
            pushover.notify(prline, prline2, module=module)

        if mylar.CONFIG.BOXCAR_ENABLED:
            boxcar = notifiers.BOXCAR()
            boxcar.notify(prline=prline, prline2=prline2, module=module)

        if mylar.CONFIG.PUSHBULLET_ENABLED:
            pushbullet = notifiers.PUSHBULLET()
            pushbullet.notify(prline=prline, prline2=prline2, module=module)

        if mylar.CONFIG.TELEGRAM_ENABLED:
            telegram = notifiers.TELEGRAM()
            telegram.notify(prline2)

        if mylar.CONFIG.SLACK_ENABLED:
            slack = notifiers.SLACK()
            slack.notify("Mylar metatagging error: ", prline2, module=module)

        if mylar.CONFIG.MATTERMOST_ENABLED:
            mattermost = notifiers.MATTERMOST()
            mattermost.notify("Mylar metatagging error: ", prline2, module=module)

        if mylar.CONFIG.DISCORD_ENABLED:
            discord = notifiers.DISCORD()
            discord.notify(filename, message, module=module)

        if mylar.CONFIG.EMAIL_ENABLED and mylar.CONFIG.EMAIL_ONPOST:
            logger.info("Sending email notification")
            email = notifiers.EMAIL()
            email.notify(prline2, "Mylar metatagging error: ", module=module)

        if mylar.CONFIG.GOTIFY_ENABLED:
            gotify = notifiers.GOTIFY()
            gotify.notify("Mylar metatagging error: ", prline2, module=module)
    except Exception as e:
        logger.warn('[NOTIFICATION] Unable to send notification: %s' % e)

    return
