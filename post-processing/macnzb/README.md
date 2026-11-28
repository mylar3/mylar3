# MacNZB → Mylar

For Mylar's blackhole mode with MacNZB as the download client. Mylar drops `.nzb`
files into MacNZB's watch folder and picks finished downloads up with its folder monitor, so on its own it
never hears about downloads that fail. Those issues would stay **Snatched** forever.

`MacNZBToMylar.py` closes that gap. MacNZB runs it once each job ends. For a job that **failed** (eg. the
par2 repair failed) it calls Mylar's `downloadFailed` API. Mylar then marks that download as failed, so the
same result is never grabbed again, and searches for the issue again when *Automatically retry failed
downloads* is on.

Completed jobs are left to the folder monitor. A job reported as **incomplete** (articles were missing but
there were no par2 files to repair it with) is also left to the folder monitor when MacNZB still moved it to
Mylar's folder monitor folder: Mylar checks each file there and fails the download only if a file really is
damaged. If MacNZB held it back instead, it is treated like a failed job.

## Setup

1. In Mylar, enable the API and copy the API key (Settings › Web Interface › API), and turn on Failed
   Download Handling (Settings › Download Settings).
2. Copy `../autoProcessComics.cfg.sample` to `autoProcessComics.cfg` (in this folder or in `post-processing/`)
   and set `host`, `port`, `apikey` and, if Mylar runs under one, `web_root`.
3. In MacNZB's settings, set the post-processing script to the full path of `MacNZBToMylar.py`.

It needs only Python 3's standard library.

## What MacNZB passes

| Environment variable | Argument | Meaning |
| --- | --- | --- |
| `MACNZB_DIRECTORY` | 1 | the job's folder |
| `MACNZB_NAME` | 2 | the job name, eg. `Deadpool 027 (2014) (Digital) (Nahga-Empire)` |
| `MACNZB_STATUS` | 3 | `completed`, `failed` or `incomplete` |
| `MACNZB_MESSAGE` | | why it failed (may be empty) |

The job name is matched against the names of downloads Mylar has snatched, ignoring spaces and brackets.

## The API call

```
/api?cmd=downloadFailed&apikey=…&nzb_name=<job name>&nzb_folder=<folder>&status=failed|incomplete&message=<text>
```

It returns `{"success": true, "data": {"handled": …, "reason": …, "issueid": …}}`. Any download client's
script can use it.
