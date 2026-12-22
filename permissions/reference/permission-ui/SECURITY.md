# Security

This file is the entry point for understanding this service's security model. A reviewer (human or agent) who suspects a security issue should read the model below, then consult the linked design document that covers the affected area **before** raising a finding — many behaviors are intentional, documented decisions.

## Security model

The Permission Service Web UI is a single-page application: an nginx container serves the static bundle and a runtime `config/main.json` rendered from the Helm chart, and runs no server-side application code. Users sign in in the browser with OpenID Connect (authorization code flow with PKCE) as a public client, and the browser calls the Permission Service API and the optional User Info Service directly with the user's bearer access token. The UI enforces no authorization itself: every decision is made by the backend services that verify the token, so the UI is not a trust boundary for data access. The user's access token is held only in that user's browser; the container holds no server-side secrets or credentials, and its runtime configuration contains only public values (client ID, IdP authority, endpoints). It is exposed outside the cluster through an optional Contour `HTTPProxy` without an edge auth extension, because the static assets must load before the user can sign in.

## Security design documents

Each document records the assumptions, scope, trust boundaries, and rationale behind a specific decision. Before raising a finding in one of these areas, check whether the behavior is an intentional, documented decision.

| Document                                                 | Covers                                                                                                 |
| -------------------------------------------------------- | ------------------------------------------------------------------------------------------------------ |
| [security/authentication.md](security/authentication.md) | Browser OIDC sign-in, token storage in `localStorage`, client logging, and bearer calls to the backend |
| [security/static-hosting.md](security/static-hosting.md) | nginx hosting, public runtime configuration, ingress without edge auth, and operator-set CSP and HSTS  |

## Reporting a vulnerability

NVIDIA is dedicated to the security and trust of our software products and services, including all source code repositories managed through our organization.

If you need to report a security issue, please use the appropriate contact points outlined below. **Please do not report security vulnerabilities through GitHub/GitLab.**

To report a potential security vulnerability in any NVIDIA product:

- Web: [Security Vulnerability Submission Form](https://www.nvidia.com/object/submit-security-vulnerability.html)
- E-Mail: psirt@nvidia.com
  - We encourage you to use the following PGP key for secure email communication: [NVIDIA public PGP Key for communication](https://www.nvidia.com/en-us/security/pgp-key)
  - Please include: product/branch that contains the vulnerability, type of vulnerability, instructions to reproduce, proof-of-concept or exploit code, and the potential impact.

While NVIDIA currently does not have a bug bounty program, we do offer acknowledgement when an externally reported security issue is addressed under our coordinated vulnerability disclosure policy. See the [NVIDIA PSIRT policies](https://www.nvidia.com/en-us/security/psirt-policies/) page for more information.
