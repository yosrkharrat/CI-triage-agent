# The sandbox job's image: bash, git and a Python toolchain for the repository
# under test, plus `entry.py`, which runs the reproduction script it is handed
# and reports how it ended. Nothing of ci-triage is installed here, and no
# credential is baked in: the job has no identity, and reports through a SAS
# URL for one blob that the worker hands it per run.
FROM python:3.12
RUN useradd --uid 1000 --create-home sandbox
COPY entry.py /opt/ci-triage/entry.py
USER sandbox
ENV HOME=/tmp WORK=/tmp/work
ENTRYPOINT ["python3", "-I", "/opt/ci-triage/entry.py"]
