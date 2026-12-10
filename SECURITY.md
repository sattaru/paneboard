# Security Policy

## Supported versions

Only the latest commit on the `main` branch is supported. Security fixes are not backported to older snapshots.

## Scope and threat model

This tool is designed to run on localhost only. The server binds to the local machine and is not meant to be exposed to a network, the internet, or other users. Please keep it that way. Running it behind a reverse proxy or on a shared host is outside the supported model.

Secrets (for example API tokens) are stored unencrypted on any platform other than Windows. Treat the config and state files as sensitive on macOS and Linux, and restrict file permissions accordingly.

## Reporting a vulnerability

Please do not open a public issue for security problems.

Instead, open a private GitHub security advisory on this repository: go to the **Security** tab, choose **Advisories**, then **Report a vulnerability**. Include the affected version or commit, the steps to reproduce, and the impact you expect. We will acknowledge the report and work on a fix before any public disclosure.
