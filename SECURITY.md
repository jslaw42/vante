# Security policy

## Reporting a vulnerability

Please report vulnerabilities **privately** through GitHub's [private vulnerability reporting](https://github.com/jslaw42/vante/security/advisories/new). Do not open a public issue.

Include what you found, how to reproduce it, and the impact you expect. You should get a first response within a week.

## Supported versions

vante is pre-1.0. Only the latest release receives fixes.

## Scope

Of particular interest:

- Escapes from the adapter container sandbox (privileges, mounts, network)
- Secrets ending up in project directories, logs, evidence or exports
- Data leaving the host unexpectedly (telemetry, tracing, third-party calls)
- Untrusted tool or web output influencing the host beyond its intended path
