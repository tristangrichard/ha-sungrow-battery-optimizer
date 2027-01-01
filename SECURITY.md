# Security policy

## Supported versions

Fixes go into the latest release. Please update before you report.

## Reporting a vulnerability

Please don't open a public issue. [Report it privately](https://github.com/tristangrichard/ha-sungrow-battery-optimizer/security/advisories/new) on GitHub instead, with:

- the version of the integration and of Home Assistant
- what someone could do with it, and what access they need first
- how to reproduce it

This is a private project maintained in spare time, so there is no guaranteed response time. When a fix is released, you are credited in the advisory if you want to be.

## What counts

For example, a way to send commands to the inverter without the right to do so in Home Assistant, or a diagnostics file that contains a password or token.

A bad plan or an unexpected charge is a bug: [open an issue](https://github.com/tristangrichard/ha-sungrow-battery-optimizer/issues/new/choose). If the battery does something it shouldn't, turn off **Control** first.

Problems in Home Assistant or in the inverter's own integration belong with those projects.
