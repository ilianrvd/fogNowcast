"""Weekly dependency probe (see .github/workflows/deps-probe.yml).

Compares the newest installed versions (installed without upper bounds) with the
bounds in requirements.txt, and the test results with the newest versions against
the results with the bounded versions. Only tests that fail with the newest
versions and pass with the bounded ones count. Writes a Markdown report and
prints the number of problems (0 = nothing to report).

Usage: python tools/deps_probe.py REQUIREMENTS REPORT_MD BOUNDED_JUNIT_XML LATEST_JUNIT_XML
"""
import os
import sys
import xml.etree.ElementTree as ET
from importlib.metadata import PackageNotFoundError, version

from packaging.requirements import Requirement


def read_requirements(path):
    """Return (requirement, held) pairs. A line with "# hold" is a deliberate pin:
    the probe keeps its bound and does not report newer versions."""
    reqs = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            spec, _, comment = line.partition("#")
            spec = spec.strip()
            if spec:
                reqs.append((Requirement(spec), "hold" in comment))
    return reqs


def failed_tests(junit_path):
    """Return the ids of failed or errored tests, or None if there is no report."""
    if not os.path.exists(junit_path):
        return None
    failed = set()
    for case in ET.parse(junit_path).getroot().iter("testcase"):
        if case.find("failure") is not None or case.find("error") is not None:
            failed.add(f"{case.get('classname')}::{case.get('name')}")
    return failed


def main():
    req_path, report_path, bounded_xml, latest_xml = sys.argv[1:5]

    rows, outside = [], []
    for req, held in read_requirements(req_path):
        try:
            v = version(req.name)
        except PackageNotFoundError:
            v = "—"
        ok = v != "—" and req.specifier.contains(v, prereleases=False)
        mark = "задържана" if held else ("да" if ok else "**не**")
        rows.append(f"| {req.name} | `{req.specifier}` | {v} | {mark} |")
        if not ok and not held:
            outside.append(req.name)

    bounded = failed_tests(bounded_xml) or set()
    latest = failed_tests(latest_xml)
    if latest is None:
        new_failures = ["(няма отчет от тестовете с най-новите версии)"]
    else:
        new_failures = sorted(latest - bounded)

    lines = [
        "Седмична проба на зависимостите: инсталирани са най-новите версии без горните граници от `requirements.txt`"
        " (освен задържаните с `# hold`).",
        "",
        "| Пакет | Граница | Най-нова | В границата |",
        "|---|---|---|---|",
        *rows,
        "",
    ]
    if new_failures:
        lines += ["Тестове, които падат само с най-новите версии:", ""]
        lines += [f"- `{t}`" for t in new_failures]
    else:
        lines.append("С най-новите версии не пада нито един тест, който минава с версиите в границите.")
    if bounded:
        lines += ["", f"Падат и с версиите в границите (не са от новите версии): {len(bounded)}."]
    lines.append("")
    if outside and not new_failures:
        lines.append("Границата може да се вдигне с отделен PR.")
    elif outside:
        lines.append("Границата остава, докато кодът не се поправи за новата версия.")
    elif new_failures:
        lines.append("Всички версии са в границите, но тестове падат. Вероятно е косвена зависимост.")

    with open(report_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print(len(outside) + len(new_failures))


if __name__ == "__main__":
    main()
