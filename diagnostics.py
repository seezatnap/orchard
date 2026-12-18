"""Actionable, bounded diagnostics without copying arbitrary log lines to job lists."""

import re


def diagnose(phase, status, log, timeout=None, *, restricted=False):
    def result(code, message, hint):
        return {"phase": phase, "code": code, "message": message, "hint": hint}

    if restricted and ("sandbox-exec:" in log or "Worker mode mismatch" in log):
        return dict(
            result(
                "restricted_runner",
                "The restricted command could not start.",
                "Check macOS sandbox compatibility and the worker mode before reconnecting.",
            ),
            phase="infrastructure",
        )
    if phase == "infrastructure":
        if "Input artifact download or verification failed" in log:
            return result(
                "artifact_input_failed",
                "Orchard could not fetch and verify the R2 input file. The command did not start.",
                "Check R2 connectivity and the producer's retained file. If the checksum differs, regenerate the file and submit its new ID.",
            )
        if "lease expired" in log.lower():
            return result(
                "lease_expired",
                "The worker stopped renewing its lease.",
                "Check worker connectivity and sleep settings. Verify any side effects before rerunning.",
            )
        if "R2 upload failed for " in log:
            return result(
                "output_failed",
                "Orchard could not save all output files.",
                "Check saved files before rerunning. The console identifies the affected file and upload step. For HTTP 5xx check coordinator and storage availability.",
            )
        if "space" in log.lower():
            return result(
                "scratch_space",
                "The worker has insufficient disk space.",
                "Free scratch space or select another worker.",
            )
        if "upload" in log.lower() or "output" in log.lower():
            return result(
                "output_failed",
                "Orchard could not save the job output.",
                "Check output size, remaining storage budget and R2 connectivity before rerunning.",
            )
        return result(
            "worker_error",
            "Worker or project transfer failed.",
            "Check the console, worker health and storage connectivity before retrying.",
        )
    if "Timed out" in log[-160:]:
        return result(
            "timeout",
            f"Job exceeded the {timeout}s time limit." if timeout else "Job timed out.",
            (
                "Check saved files for partial results before retrying. "
                if phase == "execution"
                else ""
            )
            + "Allow time for setup as well as execution. Increase timeout or split the work.",
        )
    if phase == "preparation" and "Unavailable worker resource" in log:
        return result(
            "resource_unavailable",
            "The selected Python environment or dataset is no longer available.",
            "Check the console for the name. Refresh the worker inventory and select an available version or ask the operator to restore it.",
        )
    if restricted and "Failed to install " in log:
        return result(
            "requirements_failed",
            "The offline Python installation failed.",
            "Include compatible wheels and their dependencies in the project and reference them with --find-links in the requirements file.",
        )
    if restricted and ("Operation not permitted" in log or "Permission denied" in log):
        return result(
            "restricted_access",
            "An operation was denied during a restricted job.",
            "Check the console for the denied operation. Use the project, selected dataset and $ORCHARD_OUTPUT. Package network dependencies in advance.",
        )
    if "File is not a zip file" in log:
        return dict(
            result(
                "invalid_archive",
                "The worker could not open the project.",
                "Check the archive with orchard-agent check and update older ZIP-only workers.",
            ),
            phase="preparation",
        )
    headers = sorted(
        set(
            re.findall(
                r"fatal error: ['\"]?([\w./+\-]+)(?:['\"] file not found|: No such file or directory)",
                log,
            )
        )
    )
    if headers:
        return result(
            "missing_header",
            "Compiler could not find " + ", ".join(headers[:8])[:600] + ".",
            "Include the missing headers and verify -I paths relative to the project root. Run orchard-agent check --cpp with the same flags.",
        )
    for pattern, code, hint in [
        (
            r"No module named ['\"]([\w.\-]+)",
            "missing_module",
            "Add the package to your requirements file and pass --requirements to the agent.",
        ),
        (
            r"([\w.+/\-]{1,256}): command not found",
            "missing_tool",
            "Use the Apple tools provided by the restricted worker or include a compatible binary in the project."
            if restricted
            else "Install the tool on the worker PATH and declare it with --tool.",
        ),
        (
            r"([\w.+/\-]{1,256}): No such file or directory",
            "missing_file",
            "Check the working directory and package the file using --include.",
        ),
    ]:
        match = re.search(pattern, log)
        if match:
            return result(code, "Missing dependency or path: " + match[1][:180], hint)
    if "Failed to install " in log:
        return result(
            "requirements_failed",
            "Python requirements installation failed.",
            "Review pip output for the first unsatisfied dependency. Verify the worker Python version, index access and pinned versions.",
        )
    if "Could not create a Python virtual environment" in log:
        return result(
            "venv_failed",
            "Python environment creation failed.",
            "Verify python3 -m venv works on the worker, including ensurepip.",
        )
    if phase == "preparation":
        return result(
            "setup_failed",
            "Project setup failed before the command ran.",
            "Check the console for the failing tool or package. Verify paths, Python and dependency versions.",
        )
    return result(
        "command_failed",
        f"Command exited with status {status}.",
        "Inspect the last console lines and verify the command and its working directory. Add stderr output if the command was silent.",
    )
