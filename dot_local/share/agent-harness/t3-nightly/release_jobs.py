"""Personal Linux nightly check for new stable Blood releases."""
import os
import re
import runpy


def newer_blood_versions(pin_text, tags):
    def number(tag):
        return tuple(map(int, tag[1:].split(".")))

    versions = {parts[1] for line in pin_text.splitlines()
                if (parts := line.split()) and parts[0] == "blood" and len(parts) > 1}
    if len(versions) != 1 or not re.fullmatch(r"v\d+\.\d+\.\d+", pinned := versions.pop()):
        raise ValueError("missing or inconsistent Blood compiler pins")
    stable = {tag for tag in tags.splitlines() if re.fullmatch(r"v\d+\.\d+\.\d+", tag)}
    if not stable:
        raise ValueError("no stable Blood releases found")
    return sorted((tag for tag in stable if number(tag) > number(pinned)), key=number)


def blood_release_item(tag, todo, description, to_html):
    request, marker, _ = description.partition("\nFinished when:")
    if not marker or "\nSaid:" not in request:
        raise ValueError("incomplete Blood upgrade request")
    return {
        "name": f"Check and integrate Blood {tag}", "state": todo,
        "external_source": "blood-release", "external_id": tag,
        "description_html": to_html(
            f"{request.rstrip()}\nFinished when: Check Blood {tag} for breaking changes, update the commands "
            "and game experiment, and compare speed, size and test coverage with the previous version. "
            "Verify the published downloads and personal installations. During installation, "
            "refresh and verify the installed guide against the same release as the compiler. "
            "After each update repeat the ticket counter with fresh agents on each available personal harness. "
            "Give them only this task in an empty directory, with the usual build restrictions.\n"
            "Build a tiny Blood command-line ticket counter. Start with ten free seats. Read one request per "
            "line from standard input, either book N or cancel N for positive whole N. Reject malformed "
            "requests and requests that would put free seats outside zero to ten, leaving the count unchanged. "
            "Print ok or rejected and the remaining free count after each line. Show it working.\n"
            "Compare with the previous run using the activity history, source and output. Record the version, "
            "which guides and existing packages were consulted before coding, whether decisions are separate "
            "from parsing and terminal access, and which exact outcomes, unchanged state after rejection, "
            "properties and sequences were tested. Record unavailable runs separately.\n"
            "Who does it: the Blood lead, started by the Coordinator\n"
            f"Release: https://github.com/anomalyco/blood/releases/tag/{tag}"),
    }


def open_jobs(pins, run, home):
    """Open upgrade work only. The normal reviewed release still supplies every binary."""
    pin_text = pins.read_text()
    result = run("gh", "api", "--paginate", "repos/anomalyco/blood/releases?per_page=100",
                 "--jq", ".[] | select(.draft == false and .prerelease == false) | .tag_name")
    if result.returncode:
        raise ValueError(f"Blood release lookup failed ({result.returncode})")
    newer = newer_blood_versions(pin_text, result.stdout)
    if not newer:
        return []
    board = runpy.run_path(str(home / ".local/bin/plane-item"))
    plane = board["Plane"](os.environ.get("PLANE_BASE_URL", board["DEFAULT_BASE"]),
                           os.environ.get("PLANE_WORKSPACE_SLUG", "personal"), board["api_key"]())
    project = plane.project("AGENT")
    todo = plane.state(plane.states(project), "Todo")["id"]
    path = f"/api/v1/workspaces/{board['quote'](plane.workspace)}/projects/{project}/issues/"
    request = plane.call("GET", f"{path}?external_source=blood-release&external_id=request")
    if (request.get("external_source"), request.get("external_id")) != ("blood-release", "request"):
        raise ValueError("unexpected Blood request lookup response")
    description = board["plain_text"](request["description_html"])
    jobs = []
    for tag in newer:
        fields = blood_release_item(tag, todo, description, board["comment_to_html"])
        source = fields["external_source"]
        try:
            found = plane.call("GET", f"{path}?external_source={source}&external_id={tag}")
        except board["Failure"] as error:
            if getattr(error.__cause__, "code", None) != 404:
                raise
        else:
            if (found.get("external_source"), found.get("external_id")) != (source, tag):
                raise ValueError("unexpected Blood release lookup response")
            continue
        item = plane.add_item(project, fields)
        jobs.append(f"AGENT-{item['sequence_id']}")
    return jobs
