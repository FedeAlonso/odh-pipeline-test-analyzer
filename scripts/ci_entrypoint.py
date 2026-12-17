#!/usr/bin/env python3
"""
CI Entry Point for Pipeline Test Analyzer.

Orchestrates the full analysis workflow inside a container:
  1. Validates required environment variables
  2. Clones odh-dashboard if FRONTEND_REPO_PATH is not set
  3. Runs comprehensive_analysis.py (automated analysis)
  4. Optionally runs the opencode (EnMaaS) agent for deep analysis + Slack/Jira posting

Usage:
  python scripts/ci_entrypoint.py

Environment variables:
  BUILD_NUMBER                Jenkins build number or "latest" (required)
  PRODUCT                     "rhoai" or "odh" (required)
  JENKINS_URL                 Jenkins server URL (required)
  JENKINS_USER                Jenkins username (required)
  JENKINS_TOKEN               Jenkins API token (required)
  FRONTEND_REPO_PATH          Path to odh-dashboard clone (optional, auto-cloned if missing)
  SKIP_DEEP_ANALYSIS          Set to "true" to skip the deep-analysis agent step (runs by default)
  SKIP_RERUN                  Set to "true" to skip test reruns
  SKIP_SLACK                  Set to "true" to skip Slack posting
  SKIP_JIRA                   Set to "true" to skip Jira operations
  CLUSTER_USERNAME            Cluster admin username (optional, from odhcluster test-variables.yml)
  CLUSTER_PASSWORD            Cluster admin password (optional, from odhcluster test-variables.yml)
  CLUSTER_API_URL             Override cluster API URL (optional — auto-extracted from build console)

Deep-analysis agent auth (unless SKIP_DEEP_ANALYSIS=true):
  EnMaaS (opencode + free hosted models):
    ENMAAS_API_KEY             EnMaaS key (Atlas-issued; VPN)
    ENMAAS_BASE_URL            Gateway URL (default https://api.enmaas.devshift.net/v1)
    ATFA_MODEL                 Primary model (default rits/deepseek-ai/DeepSeek-V4.1-Flash-1017)
    ATFA_MODEL_FALLBACKS       Comma-separated free fallback models
    ATFA_AGENT_TIMEOUT_MIN     Per-model agent timeout in minutes (default 45)
"""
import json
import os
import re
import subprocess
import sys
import urllib.request
import urllib.error
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent
WORKSPACE = Path("/workspace")
DASHBOARD_REPO_URL = "https://github.com/opendatahub-io/odh-dashboard.git"


def log(msg: str):
    print(f"[ci] {msg}", flush=True)


def is_true(env_var: str) -> bool:
    return os.getenv(env_var, "").lower() == "true"


def is_false(env_var: str) -> bool:
    return os.getenv(env_var, "").lower() == "false"


DEFAULT_ENMAAS_BASE_URL = "https://api.enmaas.devshift.net/v1"
DEFAULT_ENMAAS_MODEL = "rits/deepseek-ai/DeepSeek-V4.1-Flash-1017"
DEFAULT_ENMAAS_FALLBACKS = "rits/meta-models/Muse-Spark-Open-816B-A42B-NVFP4,rits/zai-org/glm-5-3"


def enmaas_api_key() -> str:
    """EnMaaS key (Atlas-issued). Accepts the CI/library env name too."""
    return os.getenv("ENMAAS_API_KEY") or os.getenv("TFA_ENMAAS_API_KEY") or ""


def agent_provider() -> str:
    """Deep-analysis agent provider. EnMaaS is the only supported backend."""
    return "enmaas" if enmaas_api_key() else ""


def has_agent_auth() -> bool:
    """Check if the EnMaaS deep-analysis agent is configured."""
    return agent_provider() != ""


def enmaas_model_chain() -> list:
    """Ordered free hosted model chain (primary + fallbacks); enforces rits/ only."""
    primary = os.getenv("ATFA_MODEL", DEFAULT_ENMAAS_MODEL).strip()
    extra = os.getenv("ATFA_MODEL_FALLBACKS", DEFAULT_ENMAAS_FALLBACKS)
    chain = []
    for model in [primary] + [m.strip() for m in extra.split(",") if m.strip()]:
        if not model.startswith("rits/"):
            raise SystemExit(
                f"ATFA model '{model}' is not a hosted/free EnMaaS model "
                "(must start with 'rits/'); budgeted commercial models are not allowed"
            )
        if model not in chain:
            chain.append(model)
    return chain


def _validate_slack_tokens(xoxc: str, xoxd: str) -> tuple[bool, str]:
    """Call Slack auth.test to verify tokens are valid. Returns (ok, detail)."""
    req = urllib.request.Request(
        "https://slack.com/api/auth.test",
        method="POST",
        headers={
            "Authorization": f"Bearer {xoxc}",
            "Cookie": f"d={xoxd}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        data=b"",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read())
    except (urllib.error.URLError, OSError) as exc:
        return False, f"network error: {exc}"
    except Exception as exc:
        return False, f"unexpected error: {exc}"

    if not body.get("ok"):
        error = body.get("error", "unknown")
        return False, f"auth.test failed: {error} (tokens likely expired)"
    team = body.get("team", "?")
    user = body.get("user", "?")
    return True, f"authenticated as {user} in workspace {team}"


def _validate_and_configure_slack_mcp(config: dict) -> bool:
    """Validate Slack tokens and configure MCP server if valid. Returns True if configured."""
    xoxc = os.getenv("SLACK_XOXC_TOKEN", "")
    xoxd = os.getenv("SLACK_XOXD_TOKEN", "")

    if not xoxc or not xoxd:
        missing = []
        if not xoxc:
            missing.append("SLACK_XOXC_TOKEN")
        if not xoxd:
            missing.append("SLACK_XOXD_TOKEN")
        log(f"MCP: Slack SKIPPED — missing env vars: {', '.join(missing)}")
        return False

    if not xoxc.startswith("xoxc-"):
        log(f"MCP: Slack WARNING — SLACK_XOXC_TOKEN doesn't start with 'xoxc-' (got '{xoxc[:10]}...')")
    if len(xoxd) < 20:
        log(f"MCP: Slack WARNING — SLACK_XOXD_TOKEN looks too short ({len(xoxd)} chars)")

    mcp_script = Path("/opt/slack-mcp/slack_mcp_server.py")
    if not mcp_script.exists():
        log(f"MCP: Slack SKIPPED — server script not found at {mcp_script}")
        return False

    ok, detail = _validate_slack_tokens(xoxc, xoxd)
    if not ok:
        log(f"MCP: Slack SKIPPED — {detail}")
        log("MCP: Slack tokens may need rotation — see RHOAIENG-97002")
        return False

    log(f"MCP: Slack tokens valid ({detail})")
    config["mcpServers"]["slack"] = {
        "command": sys.executable,
        "args": [str(mcp_script)],
        "env": {
            "SLACK_XOXC_TOKEN": xoxc,
            "SLACK_XOXD_TOKEN": xoxd,
            "MCP_TRANSPORT": "stdio",
        },
    }
    log("MCP: Slack server configured")
    return True


def configure_mcp_servers():
    """Write MCP server config to ~/.mcp.json with actual token values from env."""
    home = Path(os.environ.get("HOME", "/opt/app-root/src"))
    mcp_json_path = home / ".mcp.json"

    config = {"mcpServers": {}}

    # Slack MCP — configured when SLACK_XOXC_TOKEN and SLACK_XOXD_TOKEN are set.
    # Session tokens (xoxc/xoxd) expire every 2-4 weeks; refresh in Vault when needed.
    slack_ok = _validate_and_configure_slack_mcp(config)

    # Kubernetes MCP — needs KUBECONFIG or ~/.kube/config
    kubeconfig = os.getenv("KUBECONFIG", str(home / ".kube" / "config"))
    if Path(kubeconfig).exists():
        config["mcpServers"]["kubernetes-mcp-server"] = {
            "command": "kubernetes-mcp-server",
            "args": [],
            "env": {"KUBECONFIG": kubeconfig},
        }
        log(f"MCP: Kubernetes server configured (kubeconfig: {kubeconfig})")
    else:
        log(f"MCP: Kubernetes server skipped (no kubeconfig at {kubeconfig})")

    mcp_json_path.write_text(json.dumps(config))
    log(f"MCP: Config written to {mcp_json_path}")

    if agent_provider() == "enmaas":
        configure_opencode_config()


def configure_opencode_config():
    """Write the opencode config (EnMaaS provider + MCP servers) for the enmaas agent."""
    home = Path(os.environ.get("HOME", "/opt/app-root/src"))
    servers = {}
    mcp_cfg = home / ".mcp.json"
    if mcp_cfg.exists():
        for name, spec in (json.loads(mcp_cfg.read_text()).get("mcpServers") or {}).items():
            entry = {"type": "local", "command": [spec["command"]] + list(spec.get("args") or [])}
            if spec.get("env"):
                entry["environment"] = spec["env"]
            servers[name] = entry

    chain = enmaas_model_chain()
    models = {
        model: {"name": model.split("/")[-1][:48], "limit": {"context": 1048576, "output": 131072}}
        for model in chain
    }
    # opencode 1.19.x (V1 config) only understands the `provider` (singular) schema:
    # `providers` is silently dropped (logged as "unsupported ... cannot be represented in V1"),
    # which leaves the model unresolvable ("ProviderModelNotFoundError" → misleading
    # "Unexpected server error"). Custom providers use an AI SDK package via `npm` and
    # `options` (baseURL + apiKey), not `package`/`settings`/`env`.
    key_var = "ENMAAS_API_KEY" if os.getenv("ENMAAS_API_KEY") else "TFA_ENMAAS_API_KEY"
    opencode_config = {
        "model": f"enmaas/{chain[0]}",
        "default_agent": "tfa",
        "provider": {
            "enmaas": {
                "name": "EnMaaS",
                "npm": "@ai-sdk/openai-compatible",
                "options": {
                    "baseURL": os.getenv("ENMAAS_BASE_URL", DEFAULT_ENMAAS_BASE_URL),
                    "apiKey": f"{{env:{key_var}}}",
                },
                "models": models,
            }
        },
        "mcp": {"servers": servers},
        "agents": {"tfa": {"description": "Agentic TFA deep analysis", "mode": "primary"}},
    }
    path = home / ".config" / "opencode" / "opencode.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(opencode_config, indent=1))
    os.environ["OPENCODE_CONFIG"] = str(path)
    log(f"Agent: opencode config written to {path} (models: {', '.join(chain)})")


def validate_env():
    """Check required environment variables and return any missing ones."""
    required = {
        "BUILD_NUMBER": "Jenkins build number or 'latest'",
        "PRODUCT": "'rhoai' or 'odh'",
        "JENKINS_URL": "Jenkins server URL",
        "JENKINS_USER": "Jenkins username",
        "JENKINS_TOKEN": "Jenkins API token",
    }

    missing = []
    for var, desc in required.items():
        if not os.getenv(var):
            missing.append(f"  {var} — {desc}")

    if not is_true("SKIP_DEEP_ANALYSIS") and not has_agent_auth():
        missing.append(
            "  EnMaaS auth — set ENMAAS_API_KEY (free hosted models via opencode), "
            "or set SKIP_DEEP_ANALYSIS=true"
        )

    product = os.getenv("PRODUCT", "").lower()
    if product and product not in ("rhoai", "odh"):
        missing.append(f"  PRODUCT — must be 'rhoai' or 'odh', got '{product}'")

    return missing


def setup_tracer():
    """Configure tracer Quay auth if QUAY_TRACER_TOKEN is set."""
    token = os.getenv("QUAY_TRACER_TOKEN")
    if not token:
        log("Tracer: QUAY_TRACER_TOKEN not set — tracer will run without Quay auth")
        return

    home = Path(os.environ.get("HOME", "/opt/app-root/src"))
    ssh_dir = home / ".ssh"
    ssh_dir.mkdir(parents=True, exist_ok=True)
    token_file = ssh_dir / ".rhoai_quay_ro_token"
    token_file.write_text(token)
    log("Tracer: Quay auth token written")

    tracer = os.getenv("TRACER_PATH", "/usr/local/bin/tracer.sh")
    if Path(tracer).exists():
        home = Path(os.environ.get("HOME", "/opt/app-root/src"))
        auth_file = home / ".config" / "containers" / "auth.json"
        auth_file.parent.mkdir(parents=True, exist_ok=True)
        os.environ.setdefault("REGISTRY_AUTH_FILE", str(auth_file))
        result = subprocess.run(
            ["bash", tracer, "configure"],
            capture_output=True, text=True,
        )
        if "Login Succeeded" in (result.stdout + result.stderr):
            log("Tracer: skopeo login succeeded")
        else:
            log(f"Tracer: skopeo login may have failed — {result.stdout.strip()} {result.stderr.strip()}")


def extract_cluster_api_url(build_number: str) -> str:
    """Extract the cluster API URL from the build's console log via Jenkins API."""
    jenkins_url = os.getenv("JENKINS_URL", "").strip().rstrip("/")
    jenkins_user = os.getenv("JENKINS_USER", "").strip()
    jenkins_token = os.getenv("JENKINS_TOKEN", "").strip()

    if not all([jenkins_url, jenkins_user, jenkins_token]):
        return ""

    try:
        import httpx

        job_path = "components/dashboard/dashboard-e2e-tests"
        api_path = "/job/".join(job_path.split("/"))
        url = f"{jenkins_url}/job/{api_path}/{build_number}/consoleText"
        ssl_verify = os.getenv("SSL_VERIFY", "true").lower() == "true"
        resp = httpx.get(
            url,
            auth=(jenkins_user, jenkins_token),
            timeout=30,
            verify=ssl_verify,
            headers={"Range": "bytes=0-50000"},
        )
        if resp.status_code == 401:
            resp = httpx.get(
                url, timeout=30, verify=ssl_verify,
                headers={"Range": "bytes=0-50000"},
            )
        if resp.status_code not in (200, 206):
            return ""

        text = resp.text
        match = re.search(r"Cluster API URL:\s*(https://api\.\S+:\d+)", text)
        if match:
            return match.group(1)
        match = re.search(r"oc login\s+.*\s+(https://api\.\S+:\d+)", text)
        if match:
            return match.group(1)
    except Exception:
        pass

    return ""


def setup_cluster_access(product: str, build_number: str) -> bool:
    """Login to test cluster if credentials are available. Creates ~/.kube/config for K8s MCP.

    API URL is auto-extracted from the build's console log. Username and password
    come from Vault (same credentials for all clusters — odhcluster/test-variables.yml).
    """
    username = os.getenv("CLUSTER_USERNAME", "").strip()
    password = os.getenv("CLUSTER_PASSWORD", "").strip()

    if not all([username, password]):
        log("Cluster: No credentials provided — cluster inspection will be unavailable")
        return False

    api_url = os.getenv("CLUSTER_API_URL", "").strip()
    if not api_url:
        log("Cluster: Extracting API URL from build console log...")
        api_url = extract_cluster_api_url(build_number)

    if not api_url:
        log("Cluster: Could not determine API URL — cluster inspection will be unavailable")
        return False

    os.environ["CLUSTER_API_URL"] = api_url

    # Override KUBECONFIG — the e2e pipeline sets it to a workspace path that may not
    # be writable inside the TFA container (different HOME, permission denied)
    home = Path(os.environ.get("HOME", "/opt/app-root/src"))
    kubeconfig = home / ".kube" / "config"
    kubeconfig.parent.mkdir(parents=True, exist_ok=True)
    os.environ["KUBECONFIG"] = str(kubeconfig)

    ssl_verify = os.getenv("SSL_VERIFY", "true").lower() == "true"
    cmd = ["oc", "login", "-u", username, "--server", api_url]
    if not ssl_verify:
        cmd.append("--insecure-skip-tls-verify=true")

    result = subprocess.run(
        cmd, input=password + "\n", capture_output=True, text=True,
    )
    if result.returncode == 0:
        log(f"Cluster: Logged in to {api_url}")
        prefix = product.upper()
        os.environ[f"{prefix}_API_SERVER"] = api_url
        os.environ[f"{prefix}_USERNAME"] = username
        os.environ[f"{prefix}_PASSWORD"] = password
        return True
    else:
        sanitized = result.stderr.strip()
        if password and password in sanitized:
            sanitized = sanitized.replace(password, "[REDACTED]")
        log(f"Cluster: Login failed — {sanitized}")
        return False


def check_dsc_status() -> dict | None:
    """Check DataScienceCluster status. Returns dict with health info or None if unavailable."""
    try:
        result = subprocess.run(
            ["oc", "get", "datasciencecluster", "-A", "-o", "json"],
            capture_output=True, text=True, timeout=30,
        )
        if result.returncode != 0:
            log("DSC check: could not retrieve DataScienceCluster")
            return None

        data = json.loads(result.stdout)
        items = data.get("items", [])
        if not items:
            log("DSC check: no DataScienceCluster found")
            return {"healthy": False, "error": "No DataScienceCluster resource exists", "components": {}}

        dsc = items[0]
        phase = dsc.get("status", {}).get("phase", "Unknown")
        conditions = {c["type"]: c for c in dsc.get("status", {}).get("conditions", [])}

        # Component readiness from conditions (e.g. DashboardReady, KserveReady)
        # Conditions ending in "Ready" with status != "True" and reason != "Removed" are failing
        components = {}
        failing = []
        for ctype, c in conditions.items():
            if ctype.endswith("Ready") and ctype != "Ready":
                comp_name = ctype.replace("Ready", "")
                is_removed = c.get("reason", "") == "Removed"
                is_ready = c.get("status") == "True" or is_removed
                components[comp_name] = {"ready": is_ready, "removed": is_removed, "reason": c.get("reason", ""), "message": c.get("message", "")}
                if not is_ready:
                    failing.append(comp_name)

        healthy = phase == "Ready" and not failing

        status = {
            "healthy": healthy,
            "phase": phase,
            "conditions": {t: {"status": c.get("status"), "reason": c.get("reason", ""), "message": c.get("message", "")} for t, c in conditions.items()},
            "components": components,
            "failing_components": failing,
        }

        managed_count = sum(1 for c in components.values() if not c["removed"])
        if healthy:
            log(f"DSC check: healthy (phase={phase}, {managed_count} managed components)")
        else:
            fail_details = ", ".join(f"{c} ({components[c]['reason']}: {components[c]['message'][:80]})" for c in failing)
            log(f"DSC check: UNHEALTHY (phase={phase}) — {fail_details}")

        return status

    except Exception as e:
        log(f"DSC check: error — {e}")
        return None


def setup_frontend_repo():
    """Clone odh-dashboard if FRONTEND_REPO_PATH is not set."""
    frontend_path = os.getenv("FRONTEND_REPO_PATH")
    if frontend_path and Path(frontend_path).exists():
        log(f"Using existing odh-dashboard at {frontend_path}")
        return frontend_path

    clone_dir = WORKSPACE / "odh-dashboard"
    if clone_dir.exists():
        log(f"Updating existing clone at {clone_dir}")
        subprocess.run(
            ["git", "-C", str(clone_dir), "fetch", "--all", "--prune"],
            check=False,
        )
        subprocess.run(
            ["git", "-C", str(clone_dir), "checkout", "main"],
            check=False,
        )
        subprocess.run(
            ["git", "-C", str(clone_dir), "pull", "--ff-only"],
            check=False,
        )
    else:
        log(f"Cloning odh-dashboard to {clone_dir}")
        subprocess.run(
            ["git", "clone", "--depth", "50", DASHBOARD_REPO_URL, str(clone_dir)],
            check=True,
        )

    os.environ["FRONTEND_REPO_PATH"] = str(clone_dir)
    return str(clone_dir)


def run_analysis(build_number: str, product: str, skip_slack: bool = True) -> int:
    """Run comprehensive_analysis.py and return the exit code."""
    cmd = [
        sys.executable,
        str(PROJECT_ROOT / "scripts" / "comprehensive_analysis.py"),
        build_number,
        product,
        "-y",
        "--enable-trend",
    ]

    if is_true("SKIP_RERUN"):
        cmd.append("--skip-rerun")
    if skip_slack:
        cmd.append("--skip-slack")
    if is_true("SKIP_JIRA"):
        cmd.append("--skip-jira")

    log(f"Running: {' '.join(cmd)}")
    result = subprocess.run(cmd, cwd=str(PROJECT_ROOT))
    return result.returncode


def load_team_ownership() -> dict | None:
    """Load team-ownership.json from odh-dashboard repo."""
    candidates = []
    frontend = os.getenv("FRONTEND_REPO_PATH", "")
    if frontend:
        candidates.append(
            Path(frontend) / "packages/cypress/cypress/tests/e2e/team-ownership.json"
        )
    candidates.extend([
        PROJECT_ROOT.parent / "odh-dashboard/packages/cypress/cypress/tests/e2e/team-ownership.json",
        Path("/workspace/odh-dashboard/packages/cypress/cypress/tests/e2e/team-ownership.json"),
    ])
    for p in candidates:
        if p.exists():
            return json.loads(p.read_text())
    return None


def resolve_team_mention(file_path: str, ownership: dict | None) -> str:
    """Map a test file path to a Slack team @-mention string."""
    if not ownership:
        return ""
    match = re.search(r"e2e/(.+/)", file_path)
    default_name = ownership.get("default_team", "")
    teams = ownership.get("teams", [])

    target_team = None
    if match:
        subpath = match.group(1)
        for team in teams:
            for pattern in team.get("path_patterns", []):
                if subpath.startswith(pattern):
                    target_team = team
                    break
            if target_team:
                break

    if not target_team and default_name:
        for t in teams:
            if t["name"] == default_name:
                target_team = t
                break

    if not target_team:
        return ""
    gid = target_team.get("slack_group_id", "")
    handle = target_team.get("slack_handle", "")
    if gid and handle:
        if os.getenv("SUPPRESS_SLACK_MENTIONS", "").lower() in ("true", "1"):
            return f"@{handle}"
        return f"<!subteam^{gid}|{handle}>"
    return handle or ""


def extract_phase1_context(build_number: str, product: str) -> dict:
    """Extract key findings from Phase 1 MD report for the agent prompt."""
    name = product.upper()
    md_path = PROJECT_ROOT / "reports" / "current" / name / f"latest-build-{build_number}.md"

    context = {"failures": [], "flaky": [], "jira_ticket": "", "team_mentions": {}, "pipeline_failure": ""}

    if not md_path.exists():
        return context

    content = md_path.read_text()
    ownership = load_team_ownership()

    test_pattern = re.compile(
        r"^### \d+\.\s+(\S+\.cy\.ts)\s*(⚠️\s*\*\(passed on retry\)\*)?",
        re.MULTILINE,
    )
    file_pattern = re.compile(r"\*\*📁 File:\*\*\s*`([^`]+)`")

    for m in test_pattern.finditer(content):
        test_name = m.group(1).replace(".cy.ts", "")
        is_flaky = bool(m.group(2))
        if is_flaky:
            context["flaky"].append(test_name)
        else:
            context["failures"].append(test_name)
            chunk = content[m.end():m.end() + 500]
            fm = file_pattern.search(chunk)
            file_path = fm.group(1) if fm else ""
            mention = resolve_team_mention(file_path, ownership)
            if mention:
                context["team_mentions"][test_name] = mention

    # Extract pipeline failure step from MD report
    step_match = re.search(r"\*\*Failed Step:\*\*\s*`([^`]+)`", content)
    if step_match:
        context["pipeline_failure"] = step_match.group(1)

    # Extract Jira lock ticket from file (written by comprehensive_analysis.py)
    ticket_file = Path("/app/jira-ticket.txt")
    if ticket_file.exists():
        context["jira_ticket"] = ticket_file.read_text().strip()

    return context


def find_previous_build_ticket(build_number: str, product: str) -> str:
    """Search Jira for a recent analysis ticket from a previous build for trend context."""
    jira_url = os.getenv("JIRA_URL", "").strip()
    jira_user = os.getenv("JIRA_USER", "").strip()
    jira_token = os.getenv("JIRA_TOKEN", "").strip()

    if not all([jira_url, jira_user, jira_token]):
        return ""

    name = product.upper()
    try:
        import httpx

        jql = (
            f'project = RHAI AND summary ~ "Nightly Analysis" '
            f'AND summary ~ "{name}" '
            f"ORDER BY created DESC"
        )
        resp = httpx.get(
            f"{jira_url}/rest/api/3/search",
            params={"jql": jql, "maxResults": 5, "fields": "key,summary"},
            auth=(jira_user, jira_token),
            timeout=15,
            verify=os.getenv("SSL_VERIFY", "true").lower() == "true",
        )
        if resp.status_code != 200:
            return ""

        issues = resp.json().get("issues", [])
        # Find the first ticket that is NOT for the current build
        for issue in issues:
            summary = issue.get("fields", {}).get("summary", "")
            if f"-{build_number}-" not in summary:
                return issue["key"]
    except Exception:
        pass

    return ""


DEEP_ANALYSIS_OUTPUT = Path("/tmp/deep_analysis.md")


def build_deep_analysis_prompt(build_number: str, product: str, skip_slack: bool = False, dsc_status: dict | None = None) -> str:
    """Build a prescriptive prompt with exact commands for each step."""
    name = product.upper()
    context = extract_phase1_context(build_number, product)
    jira_ticket = context.get("jira_ticket", "")
    cluster_url = os.getenv("CLUSTER_API_URL", "").strip()
    prev_ticket = find_previous_build_ticket(build_number, product)

    md_report = f"reports/current/{name}/latest-build-{build_number}.md"
    html_report = f"reports/current/{name}/latest-build-{build_number}.html"
    screenshots_dir = f"reports/current/{name}/screenshots"
    videos_dir = f"reports/current/{name}/videos"

    failures_list = ", ".join(context["failures"]) if context["failures"] else "none"
    flaky_count = len(context["flaky"])
    pipeline_failure = context.get("pipeline_failure", "")

    team_mentions = context.get("team_mentions", {})
    team_lines = ""
    if team_mentions:
        team_lines = "\n- Team ownership (include these @-mentions next to each real failure in the Slack message):"
        for test, mention in team_mentions.items():
            team_lines += f"\n    {test} → {mention}"

    jenkins_url = os.getenv("JENKINS_URL", "").strip().rstrip("/")
    # The report is archived on the job that runs the analysis — dashboard-agentic-analysis
    # in downstream mode, dashboard-e2e-tests in inline mode. The Jenkins library exports
    # the exact URL as TFA_REPORT_URL; only fall back to the guessed URL when running
    # outside the pipeline (RHOAIENG-104581).
    report_artifact_url = os.getenv("TFA_REPORT_URL", "").strip()
    if not report_artifact_url and jenkins_url:
        report_artifact_url = (
            f"{jenkins_url}/job/components/job/dashboard"
            f"/job/dashboard-e2e-tests/{build_number}/TFA_20Analysis/"
        )

    # DSC status context
    dsc_lines = ""
    dsc_unhealthy = False
    if dsc_status is None:
        dsc_lines = "\n- DSC status: unavailable (no cluster access)"
    elif dsc_status.get("healthy"):
        components = dsc_status.get("components", {})
        managed_count = sum(1 for c in components.values() if not c.get("removed"))
        dsc_lines = f"\n- DSC status: healthy (phase={dsc_status.get('phase')}, {managed_count} managed components ready)"
    else:
        dsc_unhealthy = True
        failing = dsc_status.get("failing_components", [])
        components = dsc_status.get("components", {})
        comp_lines = []
        for c, info in components.items():
            if info.get("removed"):
                continue
            status = "ready" if info.get("ready") else f"NOT READY ({info.get('reason', '')}: {info.get('message', '')[:100]})"
            comp_lines.append(f"{c}={status}")
        dsc_lines = f"\n- DSC status: UNHEALTHY (phase={dsc_status.get('phase')}) — failing: {', '.join(failing)}"
        dsc_lines += f"\n    Components: {', '.join(comp_lines)}"

    dsc_alert_block = ""
    if dsc_unhealthy:
        dsc_alert_block = (
            "\nDSC ALERT -- The DataScienceCluster is UNHEALTHY. This likely explains test failures."
            "\nIn both the Slack message AND the deep analysis report, add a prominent banner at the TOP (before any test analysis):"
            "\n- Use :rotating_light: emoji and *bold* to make it unmissable"
            "\n- List which components are NOT READY and any condition errors"
            "\n- Explain that tests depending on these components are expected to fail"
            "\n- Check operator logs (oc logs deployment/rhods-operator -n redhat-ods-operator --tail=100) for root cause"
            "\n- Link to any Jira tickets about the operator/DSC issue\n"
        )

    prompt = f"""Nightly analysis for build {build_number} ({name}). Run every step below in order. Do NOT ask for confirmation. Do NOT skip any step.

CONTEXT:
- MD report: {md_report}
- HTML report: {html_report}
- Screenshots: {screenshots_dir}/
- Videos: {videos_dir}/
- Real failures: {failures_list}
- Real failures scope: the "Real failures" list above is the ONLY source of failure patterns.
  Do NOT create patterns for Extended-stage/Featureflagged failures (AutoML, AutoRAG, EvalHub,
  Playground, MCP, etc.), retries, or "passed on retry" tests. Extended-stage results are
  pipeline context only: mention the Extended stage at most once as a pipeline line, not as a
  failure pattern, and never add it to the Total/Passed/Failed counts.

- Pipeline failure step: {pipeline_failure or 'none (pipeline succeeded)'}
- Lock ticket: {jira_ticket or 'none'}
- Previous build ticket: {prev_ticket or 'none'}
- Cluster: {cluster_url or 'not configured'}{dsc_lines}{team_lines}
- TFA report link: {report_artifact_url or 'not available'}
{dsc_alert_block}
STEP 1 — INVESTIGATE EACH REAL FAILURE
Only investigate the tests in the "Real failures" list above. Do NOT investigate or create
patterns for Extended-stage/Featureflagged failures, retries, or "passed on retry" tests.
Ignore the Extended Tests section of the TFA report and any `Extended stage results` in the
console; those are pipeline context only.
For each real failure listed above, do ALL of the following (skip nothing):
1a. Read the MD report section for this test — note error message and failure category.
1b. Look at screenshots in {screenshots_dir}/ for this test — describe what the UI shows.
1c. Check {videos_dir}/ for a recording — describe the failure sequence if present.
1d. Grep the Jenkins console log for the test name — find the exact error and stack trace.
1e. Use K8s MCP tools to check pod health in redhat-ods-applications and redhat-ods-operator.
1f. Check operator age/version — use tracer output or `oc get csv` in redhat-ods-operator.
1g. Search Jira: read {prev_ticket or 'the previous build ticket'} comments for this same failure.
1h. Search RHAI for open bugs mentioning this test name or error. Note key, status, assignee.
1i. Search odh-dashboard repo for recent PRs touching the test file or related components. Use `gh pr list` and `gh api repos/opendatahub-io/odh-dashboard/commits`.
1j. Read the test source in the odh-dashboard repo: frontend/src/__tests__/cypress/cypress/tests/e2e/

STEP 2 — WRITE DEEP ANALYSIS
Write findings to {DEEP_ANALYSIS_OUTPUT} under a `## Deep Analysis` heading.
For each failure pattern, include: root cause, evidence, related PRs (with status), related Jira tickets (with status), trend vs previous builds, recommended action.

STEP 3 — INJECT INTO REPORTS AND UPLOAD TO JIRA
Run this exact command:
python scripts/inject_deep_analysis.py {html_report} {DEEP_ANALYSIS_OUTPUT} --update-md {md_report}{f' --jira-ticket {jira_ticket}' if jira_ticket else ''}
Verify: read the last 20 lines of {md_report} to confirm the deep analysis section was appended.

STEP 4 — POST ANALYSIS SUMMARY TO JIRA
Read the MD report to extract test counts (total, passed, failed, flaky).
Run scripts/post_analysis_summaries.py jira with the correct values:
python scripts/post_analysis_summaries.py jira --ticket {jira_ticket} --build {build_number} --platform {name} --total <N> --passed <N> --failed <N> --real-failures '<name:error:jira_key,...>' --flaky '<name1,name2>' --extra-notes '<key observation>'
"""

    slack_analysis_path = f"reports/current/{name}/slack-analysis.txt"
    slack_context_log = f"reports/current/{name}/slack-context-log.txt"
    if not skip_slack:
        prompt += f"""
STEP 5 — GATHER SLACK & JIRA CONTEXT, THEN WRITE SLACK ANALYSIS

This step has 3 phases: GATHER → ENRICH → WRITE. You MUST complete all 3. Do NOT skip to writing.
The context log at {slack_context_log} is mandatory — it proves you gathered context and lets us diagnose issues.

--- PHASE 1: GATHER SLACK CONTEXT (mandatory — do NOT skip) ---

5a. Search for the Jenkins Bot message for THIS build:
    Search BOTH channels (transition period — old builds are in the old channel):
    - mcp__slack__search_messages with query "dashboard-e2e-tests/{build_number} in:dashboard-build-notifications"
    - mcp__slack__search_messages with query "dashboard-e2e-tests/{build_number} in:team-openshift-ai-dashboard"
    Write to {slack_context_log}: "[SEARCH] Current build #{build_number}: found=<yes/no>, channel=<channel>, thread_ts=<ts>"

5b. Get historical context from the last 5 builds:
    Search BOTH channels for previous build notifications:
    - mcp__slack__search_messages with query "from:RHOAI Jenkins Bot in:dashboard-build-notifications" (limit 10)
    - mcp__slack__search_messages with query "from:RHOAI Jenkins Bot in:team-openshift-ai-dashboard" (limit 10)
    Deduplicate by build number.
    For each of the last 5 builds, use mcp__slack__get_thread to read ALL thread replies.
    Write to {slack_context_log} for EACH thread:
    "[THREAD] Build #<N>: <reply_count> replies, participants: <names>, topics: <one-line summary>"
    "[THREAD] Build #<N>: Jira tickets mentioned: <RHOAIENG-XXXXX, ...>"
    "[THREAD] Build #<N>: PRs mentioned: <PR URLs>"
    "[THREAD] Build #<N>: Key discussion: <quote or summary of important context>"

    If mcp__slack__search_messages returns empty or errors, write: "[SEARCH] FAILED: <error message>"
    If mcp__slack__get_thread returns empty, write: "[THREAD] Build #<N>: no replies"

--- PHASE 2: ENRICH WITH JIRA CONTEXT (mandatory — do NOT skip) ---

5c. For every Jira ticket found in Slack threads (from Phase 1), fetch its current status:
    Use the Jira API: curl -s -u "$JIRA_USER:$JIRA_TOKEN" "https://redhat.atlassian.net/rest/api/3/issue/<KEY>?fields=summary,status,assignee,comment"
    Write to {slack_context_log} for EACH ticket:
    "[JIRA] <KEY>: status=<status>, assignee=<name>, summary=<summary>"
    "[JIRA] <KEY>: latest comment by <author> (<date>): <first 200 chars>"

    For every PR referenced in threads, check if merged/open/closed.
    Write to {slack_context_log}: "[PR] <URL>: status=<merged/open/closed>"

--- PHASE 3: WRITE THE SLACK MESSAGE (uses context from Phases 1-2) ---

5d. Read {slack_context_log} to refresh your memory of ALL gathered context.
    Write the Slack analysis to {slack_analysis_path} (the CI pipeline will post it via webhook).
    Do NOT use mcp__slack__post_message — that posts as the user, not the bot.

    The message MUST include all of these sections:
    - Header: "*NOTE: _This is an Agentic-AI generated message_*" then Jira link (use :jira: emoji, NOT :jira2:), stats (total/passed/failed), cluster health.
    - If pipeline failed, use the specific step name from CONTEXT (e.g. "Validate RHOAI Health Failed", "Deploy RHOAI operator Failed"). Do NOT use generic labels like "INFRASTRUCTURE FAILURE".
    - Flaky tests: NEVER mention flaky tests at all. No count, no names, no "Flaky Tests" section, no "passed on retry" references. The word "flaky" must NOT appear in the Slack message.
    - TFA report link: include "{report_artifact_url}" if available.
    - Deployment info: operator SHA, build date, RHOAI version, dashboard commit.
    - Failure patterns: exactly one section per test in the "Real failures" list, and ONLY those.
      Do NOT create patterns for Extended-stage/Featureflagged failures, retries, or "passed on
      retry" tests. If the Extended stage failed, mention it at most once as a pipeline line, not
      as a pattern. The header Total/Passed/Failed must be the smoke/sanity counts from the MD
      report; never add extended/retry failures to them.
      Explain WHY, not just what. For each real failure, include the team @-mention from the
      CONTEXT above (copy the `<!subteam^...|...>` exactly as given).
    - Related PRs with status (merged/open) and whether the fix is in this build's image. USE THE PR DATA FROM PHASE 2.
    - Related Jira tickets with ACTUAL current status and assignee FROM PHASE 2. NEVER write "status unknown".
    - Trend analysis: compare vs previous builds using ACTUAL thread data from Phase 1. Reference what team members said. Show trajectory.
    - Recovery notes: tests that were previously failing but now pass.
    - Historical context: reference specific discussions from previous threads — who said what, what decisions were made, what's blocking. USE THE THREAD DATA FROM PHASE 1.

    Use Slack mrkdwn formatting (NOT markdown):
    - Bold: *text* (single asterisks). NEVER use **text** (double asterisks — Slack renders them as literal **).
    - Italic: _text_ (underscores).
    - Code: `text` (backticks).
    - Headings: Slack has NO heading syntax. Do NOT use # or ## or ###. Use *Bold Text* on its own line instead.
    - Bullet points: use • or - (both work).
    - Links: <url|text>.
    - Emojis: :emoji_name:.
    Keep under 39000 characters (Slack message limit is 40000).

5e. Verify BOTH files exist and have content:
    - Read {slack_context_log} — it MUST have at least 5 lines starting with [SEARCH], [THREAD], or [JIRA].
    - Read {slack_analysis_path} — it MUST exist and have content.
    If {slack_context_log} has fewer than 5 tagged lines, you skipped Phase 1 or 2. Go back and redo them.

5f. Before finishing, verify {slack_analysis_path}:
    - The number of `Failure Pattern` headings must equal the number of tests in the
      "Real failures" list (a hook/cleanup failure still counts as the one pattern for its spec).
    - No `Failure Pattern` heading may mention Extended/AutoML/AutoRAG/EvalHub/Playground/MCP;
      those are pipeline context, not patterns.
    - The header Total/Passed/Failed must match the smoke/sanity counts in the MD report.
    Rewrite the file if any check fails.
"""
    else:
        prompt += "\nSTEP 5 — SLACK: Skipped (no tokens configured).\n"

    return prompt


def run_deep_analysis(build_number: str, product: str, skip_slack: bool = False, dsc_status: dict | None = None) -> int:
    """Run the opencode (EnMaaS) agent for the full workflow. Returns 0 on success."""
    prompt = build_deep_analysis_prompt(build_number, product, skip_slack=skip_slack, dsc_status=dsc_status)

    if DEEP_ANALYSIS_OUTPUT.exists():
        DEEP_ANALYSIS_OUTPUT.unlink()

    if not has_agent_auth():
        log("Deep analysis: FAILED — ENMAAS_API_KEY is not set")
        return 1

    timeout_min = int(os.getenv("ATFA_AGENT_TIMEOUT_MIN", "45") or 45)
    timeout_sec = max(5, timeout_min) * 60
    chain = enmaas_model_chain()
    log(f"Running opencode agent for deep analysis (auth: EnMaaS, models: {', '.join(chain)})...")
    for model in chain:
        DEEP_ANALYSIS_OUTPUT.unlink(missing_ok=True)
        cmd = ["opencode", "run", "--model", f"enmaas/{model}", "--auto", prompt]
        try:
            result = subprocess.run(cmd, cwd=str(PROJECT_ROOT), timeout=timeout_sec)
        except subprocess.TimeoutExpired:
            log(f"Agent timed out after {timeout_min} min (model: {model})")
            continue
        if result.returncode == 0 and DEEP_ANALYSIS_OUTPUT.exists():
            break
        log(f"Agent model {model} failed (exit {result.returncode}); trying next")
    else:
        log("Agent workflow failed for every EnMaaS model — reports will not contain deep analysis")
        return 1

    if not DEEP_ANALYSIS_OUTPUT.exists():
        log(f"Deep analysis: FAILED — agent did not write {DEEP_ANALYSIS_OUTPUT}")
        return 1

    size = DEEP_ANALYSIS_OUTPUT.stat().st_size
    if size < 200:
        log(f"Deep analysis: FAILED — output too small ({size} bytes), likely incomplete")
        return 1

    log(f"Deep analysis: agent wrote {size} bytes to {DEEP_ANALYSIS_OUTPUT}")

    # Log Slack context gathering results
    name = product.upper()
    report_dir = PROJECT_ROOT / "reports" / "current" / name
    context_log = report_dir / "slack-context-log.txt"
    slack_analysis = report_dir / "slack-analysis.txt"
    if not skip_slack:
        # LLM agents occasionally normalize the artifact filenames to underscores
        # (slack_analysis.txt / slack_context_log.txt). The pipeline — verification below,
        # postprocess_slack_analysis() and the Jenkins cp step — only knows the hyphenated
        # names, so a silently renamed file means no Slack post (RHOAIENG-103754).
        # Normalize underscore variants to the canonical hyphenated names before checking.
        for stem in ("slack_analysis", "slack_context_log"):
            src = report_dir / f"{stem}.txt"
            dst = report_dir / f"{stem.replace('_', '-')}.txt"
            if src.exists() and not dst.exists():
                src.rename(dst)
                log(f"Slack artifact normalization: renamed {src.name} -> {dst.name}")
        if context_log.exists():
            content = context_log.read_text()
            tagged = [l for l in content.splitlines() if l.startswith("[")]
            log(f"Slack context log: {len(tagged)} tagged lines ({context_log.stat().st_size} bytes)")
            for line in tagged[:10]:
                log(f"  {line[:120]}")
        else:
            log("Slack context log: NOT WRITTEN — agent skipped Slack context gathering")
        if slack_analysis.exists():
            log(f"Slack analysis: {slack_analysis.stat().st_size} bytes")
        else:
            log("Slack analysis: NOT WRITTEN")

    return 0


def postprocess_slack_analysis(build_number: str, product: str):
    """Convert any leftover markdown syntax in slack-analysis.txt to Slack mrkdwn."""
    name = product.upper()
    path = PROJECT_ROOT / "reports" / "current" / name / "slack-analysis.txt"
    if not path.exists():
        return
    text = path.read_text()
    original = text
    # **bold** → *bold* (but not inside code blocks)
    text = re.sub(r'\*\*(.+?)\*\*', r'*\1*', text)
    # ### heading / ## heading / # heading → *heading* on its own line
    text = re.sub(r'^#{1,6}\s+(.+)$', r'*\1*', text, flags=re.MULTILINE)
    # :jira2: → :jira:
    text = text.replace(':jira2:', ':jira:')
    if text != original:
        path.write_text(text)
        log("Slack analysis: converted markdown → Slack mrkdwn")


def inject_deep_analysis(build_number: str, product: str, jira_ticket: str) -> int:
    """Inject deep analysis into reports and optionally upload to Jira."""
    name = product.upper()
    html_path = PROJECT_ROOT / "reports" / "current" / name / f"latest-build-{build_number}.html"
    md_path = PROJECT_ROOT / "reports" / "current" / name / f"latest-build-{build_number}.md"

    if not html_path.exists():
        log(f"Report injection: HTML report not found at {html_path}")
        return 1

    cmd = [
        sys.executable,
        str(PROJECT_ROOT / "scripts" / "inject_deep_analysis.py"),
        str(html_path),
        str(DEEP_ANALYSIS_OUTPUT),
    ]

    if md_path.exists():
        cmd.extend(["--update-md", str(md_path)])

    if jira_ticket and not is_true("SKIP_JIRA"):
        cmd.extend(["--jira-ticket", jira_ticket])

    log("Injecting deep analysis into reports...")
    result = subprocess.run(cmd, cwd=str(PROJECT_ROOT))

    if result.returncode == 0:
        log("Report injection: OK")
        if jira_ticket and not is_true("SKIP_JIRA"):
            log(f"Jira upload: OK ({jira_ticket})")
    else:
        log(f"Report injection: FAILED ({result.returncode})")

    return result.returncode


def main():
    log("Pipeline Test Analyzer — CI Entry Point")
    log("=" * 50)

    # Validate
    missing = validate_env()
    if missing:
        log("Missing required environment variables:")
        for m in missing:
            print(m, flush=True)
        sys.exit(1)

    build_number = os.getenv("BUILD_NUMBER")
    product = os.getenv("PRODUCT").lower()
    skip_deep = is_true("SKIP_DEEP_ANALYSIS")

    has_slack_tokens = bool(os.getenv("SLACK_XOXC_TOKEN")) and bool(os.getenv("SLACK_XOXD_TOKEN"))
    skip_slack = not is_false("SKIP_SLACK") and not has_slack_tokens

    log(f"Build: {build_number}")
    log(f"Product: {product}")
    log(f"Deep analysis: {'disabled' if skip_deep else 'enabled'}")
    log(f"Slack: {'disabled' if skip_slack else 'enabled (tokens present)'}")

    # Setup
    setup_tracer()
    setup_cluster_access(product, build_number)
    dsc_status = check_dsc_status()
    setup_frontend_repo()

    # Phase 1: Automated analysis
    log("")
    log("Phase 1: Automated analysis")
    log("-" * 40)
    analysis_rc = run_analysis(build_number, product, skip_slack=skip_slack)

    if analysis_rc != 0:
        log(f"Automated analysis exited with code {analysis_rc}")
        log("Skipping deep analysis — Phase 1 failed (missing artifacts or fatal error)")
        skip_deep = True

    # Configure MCP servers for the agent (Slack, K8s)
    if not skip_deep:
        configure_mcp_servers()

    # Phase 2: opencode agent — full workflow (deep analysis, Jira, Slack)
    deep_rc = 0
    if not skip_deep:
        log("")
        log("Phase 2: Agent workflow (opencode)")
        log("-" * 40)
        deep_rc = run_deep_analysis(build_number, product, skip_slack=skip_slack, dsc_status=dsc_status)

        postprocess_slack_analysis(build_number, product)

        # Fallback: if agent wrote findings but didn't inject them, do it here
        if deep_rc == 0 and DEEP_ANALYSIS_OUTPUT.exists():
            name = product.upper()
            html_path = PROJECT_ROOT / "reports" / "current" / name / f"latest-build-{build_number}.html"
            html_has_analysis = False
            if html_path.exists():
                html_has_analysis = "Deep Analysis" in html_path.read_text()[:50000]
            if not html_has_analysis:
                log("Agent did not inject analysis into reports — running fallback injection")
                context = extract_phase1_context(build_number, product)
                jira_ticket = context.get("jira_ticket", "")
                inject_deep_analysis(build_number, product, jira_ticket)
        elif deep_rc != 0:
            log("Agent workflow failed — reports will not contain deep analysis")
    else:
        log("")
        log("Phase 2: Skipped (SKIP_DEEP_ANALYSIS=true)")

    # Summary
    log("")
    log("=" * 50)
    log(f"Automated analysis: {'OK' if analysis_rc == 0 else f'FAILED ({analysis_rc})'}")
    if not skip_deep:
        agent_ok = deep_rc == 0
        log(f"Deep analysis:      {'OK' if agent_ok else 'FAILED — no analysis in report'}")

    # Exit with analysis exit code (deep analysis failures are non-fatal)
    sys.exit(analysis_rc)


if __name__ == "__main__":
    main()
