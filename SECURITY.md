# Security Policy

## Supported Versions

Only the latest release of logkeep receives security fixes.

## Reporting a Vulnerability

Please do not open a public issue for security problems. Report them privately using GitHub private vulnerability
reporting on this repository: open the **Security** tab, choose **Report a vulnerability**, and submit the form. You
will receive a response through that advisory thread.

Include the affected version, the steps to reproduce, and the expected and actual behaviour. Remove real secrets and
personal data from log lines before sharing them.

## What to know when you run it

- **The Docker socket.** Access to the socket is equivalent to root on the host. Mounting it with `:ro` stops the
  container from replacing the socket file; it does not limit which API calls can be made. logkeep only sends `GET`
  requests, and a test asserts this. To enforce it, put a filtering socket proxy in between and point `DOCKER_HOST` at it.
- **No login.** Anyone who can open the web UI can read every stored log line. Publish the port on `127.0.0.1` only, or
  put a reverse proxy with authentication in front.
- **Stored logs.** Log lines often contain tokens and personal data. They are compressed, not encrypted.
