"""The sandbox job's entrypoint. Standard library only.

Runs `CI_TRIAGE_SCRIPT` (ci_triage.sandbox.REPRO_SCRIPT, passed as an override
so the image does not need rebuilding when the script changes) with the patch
on stdin, and writes how it ended to gs://$RESULT_BUCKET/$RESULT_OBJECT.

The command it runs is untrusted. It runs with the same environment this
process has, minus the inputs it has no business reading, and it could reach
the metadata server and mint this job's token itself. That token can create
objects in the results bucket and nothing else, which is the point of the
job's service account having no other role.
"""

import base64
import json
import os
import subprocess
import sys
import urllib.parse
import urllib.request

#: Kill the command this long before the job's own 900 s timeout, so there is
#: still time to report that it timed out.
TIMEOUT = 840
OUTPUT_CHARS = 60_000


def clip(output: str) -> str:
    """The tail of the output, with the script's own `::ci-triage::` markers
    kept in front. setup-ok is printed before the command runs, so a command
    that prints more than the tail holds would otherwise read as a setup
    failure."""
    if len(output) <= OUTPUT_CHARS:
        return output
    markers = [ln for ln in output[:-OUTPUT_CHARS].splitlines()
               if ln.startswith("::ci-triage::")]
    return "\n".join([*markers, output[-OUTPUT_CHARS:]])


def token() -> str:
    req = urllib.request.Request(
        "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token",
        headers={"Metadata-Flavor": "Google"},
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)["access_token"]


def upload(result: dict) -> None:
    bucket, name = os.environ["RESULT_BUCKET"], os.environ["RESULT_OBJECT"]
    url = ("https://storage.googleapis.com/upload/storage/v1/b/"
           f"{urllib.parse.quote(bucket)}/o?uploadType=media&name={urllib.parse.quote(name)}"
           "&ifGenerationMatch=0")  # create only: a result is never overwritten
    req = urllib.request.Request(url, data=json.dumps(result).encode(), method="POST",
                                 headers={"Authorization": f"Bearer {token()}",
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30):
        pass


def main() -> int:
    script = os.environ["CI_TRIAGE_SCRIPT"]
    patch = base64.b64decode(os.environ.get("PATCH_B64", "")).decode() if os.environ.get(
        "PATCH_B64") else ""
    env = {k: v for k, v in os.environ.items()
           if k not in {"CI_TRIAGE_SCRIPT", "PATCH_B64", "RESULT_BUCKET", "RESULT_OBJECT"}}
    try:
        proc = subprocess.run(["bash", "-c", script], input=patch, env=env, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              errors="replace", timeout=TIMEOUT)
        result = {"exit_code": proc.returncode, "timed_out": False,
                  "output": clip(proc.stdout)}
    except subprocess.TimeoutExpired as exc:
        out = exc.output if isinstance(exc.output, str) else (exc.output or b"").decode(
            errors="replace")
        result = {"exit_code": None, "timed_out": True, "output": clip(out)}
    upload(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
