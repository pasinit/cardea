# Security model

Members hold no credentials of their own: the kernel holds them and performs each effect after checking the member's grant. Every call leaves a receipt. An effect that may have happened is never repeated by another route.

Out-of-scope threats, the trust boundary and how to report a problem are in [SECURITY.md](../../SECURITY.md); the layers are described in [design](../../design.md).
