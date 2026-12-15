# Quickstart: from install to a first team

This takes a Debian host from a checkout to a running team. Allow about 15 minutes. It follows the [team kit](../deploy/team-kit/README.md) and the [dev team runbook](runbooks/dev-team.md), which hold the details.

## 1. Prerequisites

- A Debian host you control, with root access.
- The kernel installed at `/opt/cardea` (see the [M1 quickstart](m1-quickstart.md)).
- A repository the team will work on, and a token for it.
- A model subscription token or API key for the team's agents.

## 2. Pick a template

Two ready host files live in `deploy/team-kit/templates/`:

| Template | Team |
| --- | --- |
| `dev-team.host.json` | PM, team lead, developers, principal engineer, UX designer working on a repository |
| `finance-desk.host.json` | A bookkeeper and a reviewer who match invoices to ledger entries; a person always pays |

Copy one to `/etc/cardea/team.host.json` and make it private:

```
sudo install -m 0600 -o root deploy/team-kit/templates/finance-desk.host.json /etc/cardea/team.host.json
```

## 3. Fill in the host file

Replace every value that ends in `example` or `.invalid` (the kit refuses to provision while any is left), and replace the placeholder `product.goals`. Set the namespace, supervisor identity, repository alias, credential names and budgets for your host.

## 4. Plan, apply and start

```
H=/etc/cardea/team.host.json
sudo python3 -I deploy/team-kit/teamsetup.py plan  --host $H
sudo python3 -I deploy/team-kit/teamsetup.py apply --host $H
```

`plan` only reads and lists what `apply` would change. `apply` is safe to run again.

## 5. Open the dashboard and add the first work item

Open the team dashboard (see the kit README for its address and port), choose your team, and add a first work item. Members wake on their schedules and mail, take the item and report on the board.

Your own host file must not contain personal data or real hostnames when you share it.
