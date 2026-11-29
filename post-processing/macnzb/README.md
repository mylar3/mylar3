# MacNZB → Mylar

For Mylar's blackhole mode with MacNZB as the download client. Mylar drops `.nzb` files into MacNZB's
watch folder and picks finished downloads up with its folder monitor, so on its own it never hears about
downloads that fail. Those issues would stay **Snatched** forever.

## What happens when a download fails

A download can fail because of the download client rather than the release, so each failed download gets
**one retry with the same NZB** before Mylar gives up on that result:

1. **First failure:** Mylar puts the same `.nzb` back in the blackhole folder and leaves the issue
   **Snatched**. MacNZB downloads it again from scratch.
2. **Second failure:** Mylar marks that result **Failed**, so it is never grabbed again. With *Enable
   Automatic-Retry for Failed Downloads* on, it then searches for the issue again and picks a different result.

Mylar keeps a copy of every NZB it sends to the blackhole folder (in `<cache dir>/blackhole_nzbs`, for 30
days) so that it can resend it. NZBs sent before this was added have no copy, so they go straight to step 2.

A failure reaches Mylar in one of two ways:

- **MacNZB reports it.** MacNZB runs `MacNZBToMylar.py` once each job ends. For a **failed** job (eg. the
  par2 repair failed) the script calls Mylar's `downloadFailed` API. Completed jobs are left to the folder
  monitor.
- **Mylar finds a corrupt file.** A job MacNZB calls complete (or **incomplete**: articles were missing and
  there were no par2 files) still lands in the folder monitor folder. Mylar checks each file there, and a
  file that fails the check counts as a failed download. That file is then moved to `<check folder>-failed`
  (eg. `~/Downloads/process-failed`), keeping its path, so it isn't checked again on every scan and the
  retried download has a clear path.

Corrupt files are never deleted: delete `<check folder>-failed` yourself once you no longer need them.

## Setup

1. **Mylar API.** In Mylar, Settings › Web Interface: tick *Enable API*, click *Generate* next to *Mylar
   API key*, and save. Under Settings › Quality & Post Processing › Failed Download Handling, keep *Enable
   Failed Download Handling* and *Enable Automatic-Retry for Failed Downloads* ticked.
2. **Script settings.** Put the API key in `autoProcessComics.cfg` in this folder (`apikey=`). Copy
   `../autoProcessComics.cfg.sample` there first if it doesn't exist. It is git-ignored because it holds
   the key.
3. **Restart Mylar** so it loads the retry code.
4. **MacNZB.** In MacNZB's settings:
   - under *Post-Processing Script*, choose `MacNZBToMylar.py` (full path:
     `~/AI Models/mylar3/post-processing/macnzb/MacNZBToMylar.py`);
   - under *Repair*, leave incomplete downloads (missing articles, no par2) on **Move to Completed, marked
     Incomplete**, so Mylar can check the files and keep the ones that are fine. *Treat as failed, keep in
     Downloading* also works, but then every incomplete job is retried even when its files were undamaged.
5. **Check it works:** run the script by hand with a made-up failed job. Mylar should answer *No Snatched
   download matches that name*, which shows the address and API key are right:

   ```bash
   MACNZB_STATUS=failed MACNZB_NAME="test job" ./MacNZBToMylar.py
   ```

The script needs only Python 3's standard library and runs with macOS's own `/usr/bin/python3`.

## What MacNZB passes

| Environment variable | Argument | Meaning |
| --- | --- | --- |
| `MACNZB_DIRECTORY` | 1 | the job's folder |
| `MACNZB_NAME` | 2 | the job name, eg. `Deadpool 027 (2014) (Digital) (Nahga-Empire)` |
| `MACNZB_STATUS` | 3 | `completed`, `failed` or `incomplete` |
| `MACNZB_MESSAGE` | | why it failed (may be empty) |
| `MACNZB_NZB_NAME` | | the `.nzb` file's name, which is Mylar's own name for the download |

The job name, then the `.nzb` file name, then the folder name are matched against the downloads Mylar has
snatched, ignoring spaces and brackets.

## The API call

```
/api?cmd=downloadFailed&apikey=…&nzb_name=<job name>&nzb_file=<.nzb file>&nzb_folder=<folder>&status=failed|incomplete&message=<text>
```

It returns `{"success": true, "data": {"handled": …, "reason": …, "issueid": …}}`. The reason is *Sent to
the download client again* for a first failure and *Marked as failed* for a second. Any download client's
script can use it.
