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
    if not description or "Said:" not in description or "Finished when:" not in description:
        raise ValueError("incomplete Blood upgrade request")
    return {
        "name": f"Check and integrate Blood {tag}", "state": todo,
        "external_source": "blood-release", "external_id": tag,
        "description_html": description + to_html(
            f"Release: https://github.com/anomalyco/blood/releases/tag/{tag}\n"
            "Take the newest release. Close older open release jobs as going on in the newest one."),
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
    originals = [row for row in plane.pages(project, "issues", fields="name,sequence_id")
                 if row["name"].startswith("Our Blood is current:")]
    if len(originals) != 1:
        raise ValueError("cannot identify the original Blood upgrade request")
    _, request = plane.lookup(f"AGENT-{originals[0]['sequence_id']}")
    path = f"/api/v1/workspaces/{board['quote'](plane.workspace)}/projects/{project}/issues/"
    jobs = []
    for tag in newer:
        fields = blood_release_item(tag, todo, request["description_html"], board["comment_to_html"])
        source = fields["external_source"]
        # Plane finds archived items by external ID even when the title has changed.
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
