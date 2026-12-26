"""Stand-in for sonar-scanner. Behaviour is chosen with FAKE_MODE; it logs what it
received to FAKE_LOG as JSON so that tests can check argv and environment."""

import json
import os
import sys
import time
from pathlib import Path

from remedy.verify.scanner import parse_properties


def main() -> int:
    # argv[1] is a JSON config written by the test: the scanner's environment is
    # scrubbed, so nothing can be passed through it.
    config = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    settings = next(
        a.split("=", 1)[1] for a in sys.argv[2:] if a.startswith("-Dproject.settings=")
    )
    props = parse_properties(Path(settings).read_text(encoding="ascii"))
    expect = config.get("expect_token", "")
    log = {
        "argv": sys.argv[2:],
        "cwd": os.getcwd(),
        "env_token_matches": os.environ.get("SONAR_TOKEN") == expect,
        "env_path": os.environ.get("PATH", ""),
        "props": props,
    }
    Path(config["log"]).write_text(json.dumps(log), encoding="utf-8")
    mode = config.get("mode", "ok")
    if mode == "fail":
        print("boom token=" + os.environ.get("SONAR_TOKEN", ""))
        return 3
    if mode == "sleep":
        time.sleep(60)
        return 0
    if mode == "unparsed":
        print("12:00:00.000 INFO  Load project settings")
        print("12:00:01.123 " + config["log_line"])
    metadata = Path(props["sonar.scanner.metadataFilePath"])
    metadata.write_text(
        "\n".join(
            [
                "projectKey=" + props["sonar.projectKey"],
                "serverUrl=" + props["sonar.host.url"],
                "ceTaskId=" + config.get("task", "task-1"),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
