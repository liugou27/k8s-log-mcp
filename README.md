# k8s-log-mcp

A read-only Kubernetes log [MCP](https://modelcontextprotocol.io) server for AI agents. It reads pod logs through `kubectl` using your existing kubeconfig — no cloud-vendor or in-house API, no credentials stored by the server.

Log filtering is entry-aware: a timestamp line and its following stack-trace lines form one entry, so a regex or time window never cuts a stack trace in half. Output is capped and keeps Java stack-anchor lines (`[ClassName.java:line]`) when truncated.

## Install

Python 3.10+ and a working `kubectl` configured with cluster access (`kubectl cluster-info`).

```bash
python3 -m pip install -r requirements.txt
```

No Python Kubernetes client is needed — authentication, TLS and context selection are handled by `kubectl`.

## Configure

| Environment variable | Default | Purpose |
|----------------------|---------|---------|
| `KUBECTL_BIN` | `kubectl` | path to the kubectl binary |
| `K8S_CALL_TIMEOUT` | `90` | timeout in seconds for each kubectl call |

The server uses whatever context and credentials are active in your kubeconfig (honours `KUBECONFIG`).

## Connect to an MCP client

```json
{
  "mcpServers": {
    "k8s-log": {
      "command": "python3",
      "args": ["/path/to/k8s-log-mcp/server.py"]
    }
  }
}
```

## Tools

| Tool | What it does |
|------|--------------|
| `list_namespaces` | list namespaces visible to the current context |
| `list_pods(namespace, app=None, phase=None)` | list pods with phase and container names; optional `app` label and phase filter |
| `container_logs(namespace, pod, container=None, grep='ERROR\|Exception', since='2h', until=None, tail=500, all_lines=False)` | read a container's logs with entry-aware filtering |

`grep` is a case-insensitive regex over whole entries. `since` / `until` accept relative windows (`30m`, `2h`, `1d`) or absolute times (`YYYY-MM-DD HH:MM:SS`, `HH:MM` for today). `since` is pushed into kubectl as `--since` / `--since-time` so the API server, not this process, bounds the read; `tail` applies only when no `since` is given, and `all_lines=true` drops `tail`. Output beyond 150KB is truncated: the first 2000 characters and Java stack-anchor lines are kept, and `truncated: true` is returned.

Entry splitting recognizes both timestamp-prefixed plain lines and JSON logs with `@timestamp` / `timestamp` / `time` / `ts` keys. Lines with no timestamp extend the current entry, so stack traces stay intact. `until` skips entries past the bound (rather than stopping at the first one), so out-of-order logs are not cut short. Absolute times are interpreted in the local timezone and converted to an RFC3339 offset for kubectl.

Typical agent flow: `list_namespaces` → `list_pods` → `container_logs`.

## Safety and scope

Every kubectl invocation is read-only (`get` / `logs`) and is passed as an argument list, never through a shell. Namespace, pod, container and app-label values are validated as Kubernetes resource names (lowercase letters, digits, `-`, `.`; starting alphanumeric), so a value beginning with `-` cannot be parsed as a kubectl flag. The server stores no tokens or kubeconfig data.

There is no namespace allowlist: the agent can read whatever your kubeconfig context can read, so point it at a least-privilege service account. Each call returns at most 150KB to the model. Logs can contain secrets or personal data — review `grep` patterns and avoid pasting raw output into external systems, since the filtered log text is handed to the model.

## Quick check

```bash
python3 -m py_compile server.py log_filter.py
python3 -c "
from log_filter import filter_log, truncate_log
text = '''2026-12-09 10:00:00 INFO start
2026-12-09 10:00:01 ERROR boom
    at com.example.Foo.bar(Foo.java:42)
2026-12-09 10:00:02 INFO done'''
print(filter_log(text, grep='ERROR', since=''))
"
```

Expected: the ERROR line and the `at com.example.Foo.bar(Foo.java:42)` stack frame, with the INFO lines excluded. JSON log lines carrying `@timestamp` are split into entries the same way.

## License

MIT
