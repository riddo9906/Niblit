"""Read-only static security and repository-health scanners.

The scanners never execute target code, perform network requests, read environment
or key files, or write into scanned repositories. Findings are heuristic review
leads and deliberately omit source-line contents.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

_SAFE_EXTENSIONS = {
    ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".py", ".java", ".kt",
    ".cs", ".rb", ".go", ".rs", ".php", ".xml", ".xsd", ".yaml", ".yml",
    ".json", ".toml", ".properties", ".md", ".gradle", ".kts",
}
_SAFE_FILENAMES = {".gitignore", ".dockerignore"}
_SKIP_DIRS = {
    ".git", ".svn", ".hg", ".ssh", ".aws", ".azure", ".venv", "venv",
    "node_modules", "__pycache__", ".pytest_cache", ".mypy_cache", ".next",
    "dist", "build", "target", "vendor", "secrets", "credentials", "certs",
    "private", "keys", "keystore",
}
_SENSITIVE_FILE = re.compile(
    r"^(?:\.env(?:\..*)?|\.npmrc|\.pypirc|\.netrc|\.dockerconfigjson|"
    r"credentials?(?:\..*)?|secrets?(?:\..*)?|tokens?(?:\..*)?|oauth(?:\..*)?|"
    r"client[_-]?secret(?:\..*)?|service[-_]?account(?:[-_].*)?\.json|"
    r"id_rsa|id_ed25519|.*\.(?:pem|key|p12|pfx|jks|keystore))$",
    re.IGNORECASE,
)


def _inside(root: Path, candidate: Path) -> bool:
    try:
        candidate.relative_to(root)
        return True
    except ValueError:
        return False


def _scan_root(repository_root: Path, sub_path: str = "") -> Path:
    root = Path(repository_root).expanduser().resolve(strict=True)
    if not root.is_dir():
        raise ValueError("registered target is not a directory")
    if not isinstance(sub_path, str) or "\x00" in sub_path:
        raise ValueError("sub_path must be a valid relative path")
    relative = Path(sub_path) if sub_path else Path(".")
    if relative.is_absolute() or any(part == ".." for part in relative.parts):
        raise ValueError("sub_path must remain inside the registered target")
    candidate = (root / relative).resolve(strict=True)
    if not _inside(root, candidate):
        raise ValueError("resolved scan path escapes the registered target")
    if not candidate.is_dir():
        raise ValueError("sub_path must identify a directory")
    return candidate


def _inventory(repository_root: Path, sub_path: str = "", *,
               max_files: int = 2500, max_file_bytes: int = 350_000,
               max_total_bytes: int = 10_000_000) -> dict[str, Any]:
    base = _scan_root(repository_root, sub_path)
    inventory: list[str] = []
    sources: list[dict[str, Any]] = []
    skipped = {"sensitive_path": 0, "unsupported_type": 0,
               "oversized": 0, "unreadable": 0, "budget": 0}
    total_bytes = 0

    for current, dirs, filenames in os.walk(base, topdown=True, followlinks=False):
        current_path = Path(current)
        kept_dirs = []
        for dirname in dirs:
            directory = current_path / dirname
            if dirname.casefold() in _SKIP_DIRS or directory.is_symlink():
                skipped["sensitive_path"] += 1
                continue
            kept_dirs.append(dirname)
        dirs[:] = kept_dirs

        for filename in sorted(filenames):
            if len(inventory) >= max_files:
                skipped["budget"] += 1
                break
            full = current_path / filename
            try:
                resolved = full.resolve(strict=True)
                if not _inside(base, resolved) or not _inside(Path(repository_root).resolve(), resolved):
                    skipped["sensitive_path"] += 1
                    continue
                if not resolved.is_file():
                    continue
                rel = resolved.relative_to(base).as_posix()
            except (OSError, ValueError):
                skipped["unreadable"] += 1
                continue

            inventory.append(rel)
            if _SENSITIVE_FILE.match(filename):
                skipped["sensitive_path"] += 1
                continue
            if resolved.suffix.casefold() not in _SAFE_EXTENSIONS and filename.casefold() not in _SAFE_FILENAMES:
                skipped["unsupported_type"] += 1
                continue
            try:
                size = resolved.stat().st_size
                if size > max_file_bytes:
                    skipped["oversized"] += 1
                    continue
                if total_bytes + size > max_total_bytes:
                    skipped["budget"] += 1
                    break
                content = resolved.read_text(encoding="utf-8")
                if "\x00" in content:
                    skipped["unsupported_type"] += 1
                    continue
                total_bytes += size
                sources.append({"path": rel, "text": content, "bytes": size})
            except (OSError, UnicodeError):
                skipped["unreadable"] += 1

        if len(inventory) >= max_files or skipped["budget"]:
            break

    return {
        "root": base,
        "inventory_paths": inventory,
        "sources": sources,
        "scanned_bytes": total_bytes,
        "skipped": skipped,
    }


def _first_location(files: list[dict[str, Any]], pattern: re.Pattern[str]) -> dict[str, Any] | None:
    for item in files:
        for number, line in enumerate(item["text"].splitlines(), start=1):
            if pattern.search(line):
                return {"file": item["path"], "line": number}
    return None


def _has(files: list[dict[str, Any]], pattern: re.Pattern[str]) -> bool:
    return any(pattern.search(item["text"]) for item in files)


def scan_saml_static(repository_root: Path, sub_path: str = "", *,
                     max_files: int = 2500, max_findings: int = 60) -> dict[str, Any]:
    result = _inventory(repository_root, sub_path, max_files=max_files)
    files = result["sources"]
    saml_files = [
        item for item in files
        if re.search(r"\b(?:SAML|Saml|saml|NameID|AssertionID|InResponseTo|AuthnRequest|urn:oasis:names:tc:SAML)\b", item["text"])
    ]
    findings: list[dict[str, Any]] = []

    def add(rule_id: str, severity: str, title: str, detail: str,
            remediation: str, location: dict[str, Any] | None = None) -> None:
        if len(findings) < max_findings:
            findings.append({
                "id": rule_id, "severity": severity, "title": title,
                "detail": detail, "location": location,
                "confidence": "heuristic", "remediation": remediation,
            })

    if saml_files:
        unsafe = re.compile(r"\b(?:noent|resolveExternals|loadDTD|dtdload|expandEntities)\s*[:=]\s*true\b|<!DOCTYPE\b", re.I)
        location = _first_location(saml_files, unsafe)
        if location:
            add("SAML_XML_PARSER_UNSAFE", "critical", "Unsafe XML parser configuration",
                "A parser option or DTD declaration associated with external entity expansion was found.",
                "Disable DTD loading and external entity expansion; use a hardened namespace-aware parser with secure processing enabled.", location)

        weak_algorithm = re.compile(r"(?:rsa|dsa|hmac)[-_]?sha1|xmldsig#sha1|digestmethod[^;\n]{0,100}sha1", re.I)
        location = _first_location(saml_files, weak_algorithm)
        if location:
            add("SAML_WEAK_SIGNATURE_ALGORITHM", "high", "Weak SHA-1 signature or digest algorithm indicator",
                "A SHA-1-based signature or digest algorithm reference was found in SAML candidate code/config.",
                "Reject SHA-1 signature and digest algorithms; configure the IdP/SP to use a currently approved strong algorithm and verify the algorithm at runtime.", location)

        wrapping = re.compile(r"(?:getElementsByTagName|selectNodes|selectSingleNode|xpath|findAll|querySelectorAll)\s*\([^)]*(?:Assertion|Response)|(?:Assertion|Response)[^;\n]{0,120}(?:firstChild|first\(|\[0\])", re.I)
        location = _first_location(saml_files, wrapping)
        if location:
            add("SAML_XSW_NODE_BINDING", "critical", "Potential XML Signature Wrapping node-selection risk",
                "Assertion/Response selection appears separate from a clearly identifiable verified-node binding; manual control-flow review is required.",
                "Bind validation and consumption to the exact signed XML node returned by the signature verifier; reject duplicate IDs and ambiguous assertions.", location)

        signature = re.compile(r"\b(?:checkSignature|verifySignature|validateSignature|validateSignedXml|validateSignatureValue|getSignedReferences|verifySignedAssertion)\s*\(", re.I)
        if not _has(saml_files, signature):
            add("SAML_SIGNATURE_VALIDATION_MISSING", "high", "No static signature-verification indicator found",
                "No recognized signature-verification call was found in SAML candidate files; a differently named helper or dependency may provide it.",
                "Verify the expected Response and/or Assertion signature using a pinned trusted IdP key, enforce allowed algorithms, and consume only the verified node.")

        response_signature = re.compile(r"\b(?:verify|check|validate)(?:Saml)?ResponseSignature\b|\bResponseSignature(?:Valid|Verified|Checked)?\b", re.I)
        assertion_signature = re.compile(r"\b(?:verify|check|validate)(?:Saml)?AssertionSignature\b|\bAssertionSignature(?:Valid|Verified|Checked)?\b", re.I)
        response_covered = _has(saml_files, response_signature)
        assertion_covered = _has(saml_files, assertion_signature)
        if (_has(saml_files, signature) or response_covered or assertion_covered) and not (response_covered and assertion_covered):
            add("SAML_RESPONSE_ASSERTION_SIGNATURE_COVERAGE_REVIEW", "medium",
                "Response-versus-Assertion signature coverage needs review",
                "Static indicators do not clearly establish which signed SAML object is required and verified. Confirm the trust model and that the exact verified Response or Assertion node is the one consumed.",
                "Document the accepted signed-object model (signed Response, signed Assertion, or both), enforce the expected signature and trusted key, and consume only the exact verified node.")

        claim = re.compile(r"(?:NameID|nameID|name_id|profile\.email|claims?\.email|attributes?\[['\"](?:email|mail)|getUserByEmail|findOne\s*\(\s*\{\s*email)", re.I)
        issuer = re.compile(r"\b(?:issuer|issuerUri|issuer_uri)\b[^;\n]{0,120}(?:===|!==|expected|allowlist|trusted|validate|match)|(?:===|!==)[^;\n]{0,120}\b(?:issuer|issuerUri|issuer_uri)\b", re.I)
        location = _first_location(saml_files, claim)
        if location and (not _has(saml_files, signature) or not _has(saml_files, issuer)):
            add("SAML_CLAIM_BINDING_REVIEW", "high", "Identity claim or NameID appears in account lookup logic",
                "An identity claim/account lookup is present without a recognizable combination of signature and issuer validation.",
                "Bind login identity to a verified issuer, verified signature, expected audience/recipient and an explicitly mapped immutable subject; do not trust email or NameID alone.", location)

        if not _has(saml_files, re.compile(r"\b(?:InResponseTo|AssertionID|assertionId|replayCache|replay_cache|consumeOnce|oneTimeUse|one_time_use)\b", re.I)):
            add("SAML_REPLAY_PROTECTION_MISSING", "high", "No static replay-protection indicator found",
                "No request-correlation, assertion-ID or replay-cache indicator was found.",
                "Validate InResponseTo against an outstanding AuthnRequest and enforce one-time AssertionID consumption with a bounded replay cache.")
        if not _has(saml_files, re.compile(r"\b(?:NotBefore|NotOnOrAfter|notBefore|notOnOrAfter|clockSkew|clock_skew|validityWindow)\b", re.I)):
            add("SAML_TIME_WINDOW_MISSING", "high", "No static assertion time-window validation indicator found",
                "No assertion validity-window or bounded clock-skew indicator was found.",
                "Validate NotBefore and NotOnOrAfter with a documented bounded clock-skew allowance; reject expired and not-yet-valid assertions.")

        acs = re.compile(r"\b(?:AssertionConsumerServiceURL|ACSUrl|acsUrl|Destination|Recipient|RelayState|relayState|redirect_uri|returnUrl|callbackUrl)\b", re.I)
        allowlist = re.compile(r"\b(?:allowlist|allow_list|allowedRedirect|allowed_redirect|validateRelayState|validate_relay_state|allowedRelayState|expectedAcs|expected_acs|exactMatch|URL\.parse|new URL\s*\()", re.I)
        location = _first_location(saml_files, acs)
        if location and not _has(saml_files, allowlist):
            add("SAML_ACS_DESTINATION_REVIEW", "medium", "ACS, Destination or redirect handling lacks an allowlist indicator",
                "ACS/Destination/redirect configuration is referenced, but no recognizable exact-match or allowlist check was found.",
                "Require exact configured ACS/Destination/Recipient matching and allowlisted redirect targets; do not accept arbitrary return URLs.", location)

    return {
        "contract": "niblit.security-audit/1", "read_only": True,
        "side_effect_level": "NONE", "scan_mode": "static_heuristic",
        "scanned_files": len(files), "inventory_file_count": len(result["inventory_paths"]),
        "scanned_bytes": result["scanned_bytes"], "candidate_files": len(saml_files),
        "findings": findings[:max_findings], "finding_count": len(findings[:max_findings]),
        "skipped": result["skipped"],
        "limitations": [
            "Static heuristics do not prove exploitability or absence of vulnerabilities.",
            "Cross-file control flow, runtime parser defaults, IdP metadata trust, library internals and deployment configuration require manual verification.",
            "No target code is executed, no network request is made and no scanned file is written.",
        ],
        **({"note": "No SAML-related source/config candidates were identified."} if not saml_files else {}),
    }


def scan_repo_health(repository_root: Path, sub_path: str = "", *,
                     max_files: int = 2500) -> dict[str, Any]:
    result = _inventory(repository_root, sub_path, max_files=max_files)
    names = {name.casefold() for name in result["inventory_paths"]}
    files = result["sources"]
    findings: list[dict[str, str]] = []

    def add(rule_id: str, severity: str, title: str, detail: str, remediation: str) -> None:
        findings.append({"id": rule_id, "severity": severity, "title": title,
                         "detail": detail, "remediation": remediation})

    package_locks = {"package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "yarn.lock", "bun.lock", "bun.lockb"}
    if "package.json" in names and not (package_locks & names):
        add("DEPENDENCY_LOCKFILE_MISSING", "medium", "Node dependency manifest has no recognized lockfile",
            "package.json is present, but no npm, pnpm, Yarn or Bun lockfile was found.",
            "Choose the project package manager and commit its deterministic lockfile; verify CI uses the locked install mode.")
    python_lock = {"uv.lock", "poetry.lock", "pdm.lock", "pipfile.lock", "requirements.lock"}
    if ({"requirements.txt", "pyproject.toml"} & names) and not (python_lock & names):
        add("PYTHON_LOCKFILE_MISSING", "low", "Python dependency declarations have no recognized lockfile",
            "requirements.txt or pyproject.toml exists without a recognized Python lockfile; this may be intentional for libraries.",
            "For deployable applications, consider a generated lockfile and reproducible installation workflow.")
    if "dockerfile" in names and ".dockerignore" not in names:
        add("DOCKERIGNORE_MISSING", "low", "Docker build context has no .dockerignore",
            "A Dockerfile exists, but .dockerignore was not found.",
            "Exclude VCS metadata, virtual environments, caches, local data and credentials from the Docker build context.")

    test_files = [item for item in files if re.search(r"(^|/)(tests?|__tests__)/", item["path"], re.I) or re.search(r"\.(?:test|spec)\.[cm]?[jt]sx?$", item["path"], re.I)]
    if not test_files:
        add("TEST_INVENTORY_EMPTY", "medium", "No conventional test files were found",
            "The bounded source inventory did not identify test directories or conventional test/spec names.",
            "Add focused unit and integration tests for security-sensitive boundaries.")
    ci_files = [name for name in names if re.match(r"^\.github/workflows/.*\.ya?ml$", name) or name in {".gitlab-ci.yml", "azure-pipelines.yml"}]
    if not ci_files:
        add("CI_CONFIG_NOT_FOUND", "low", "No recognized CI configuration was found",
            "No GitHub Actions, GitLab CI or Azure Pipelines configuration was identified.",
            "Add CI checks for linting, unit tests, dependency audits and build reproducibility where appropriate.")

    gitignore = next((item["text"] for item in files if item["path"].casefold() == ".gitignore"), "")
    if ".env.example" in names and not re.search(r"(?m)^\.env(?:\*|/|$)", gitignore):
        add("ENV_IGNORE_RULE_REVIEW", "medium", "Environment-file ignore rule was not recognized",
            ".env.example exists, but .gitignore did not contain a recognizable .env ignore rule. No .env file was opened.",
            "Review .gitignore and ensure real environment files are excluded while safe examples remain tracked.")

    return {
        "contract": "niblit.security-audit/1", "read_only": True,
        "side_effect_level": "NONE", "scanned_files": len(files),
        "inventory_file_count": len(result["inventory_paths"]),
        "scanned_bytes": result["scanned_bytes"],
        "test_file_count": len(test_files), "ci_file_count": len(ci_files),
        "findings": findings, "finding_count": len(findings),
        "skipped": result["skipped"],
        "limitations": [
            "This is an inventory and heuristic drift check, not a full dependency vulnerability scanner.",
            "Lockfile expectations vary by project type; findings require engineering review.",
            "No environment-file contents, tokens, private keys or certificate files are read.",
        ],
    }


__all__ = ["scan_saml_static", "scan_repo_health"]
