# Deployment comparison: this local deployment against two cloud options

One page, as the brief asks: the deployment the project actually runs, against a
cloud virtual machine and a managed container service, in cost, scaling and risk.
Prices are indicative list prices at the time of writing, not quotes, and the
cloud options are not deployed: this compares what each would cost to run the
same ten services.

|  | Local Compose (this project) | Cloud virtual machine | Managed containers |
|---|---|---|---|
| **What runs** | Ten services on one machine from `docker compose up --build`: database, one-shot migration, broker, app, two workers, four mock billers. The same files CI uses. | One VM with Docker and Compose and the same repository, plus a self-hosted GitHub runner for the deploy job. | One service per container on ECS Fargate, Cloud Run or Render, images from a registry, a managed PostgreSQL and a managed broker. |
| **Cost** | The machine already owned. No recurring spend, no account, no credential. | Indicative: a 2 vCPU / 4 GB instance is the cheapest shape that keeps ten containers comfortable, plus a small managed database; low tens of dollars a month, and the VM bills whether it is used or not. | Indicative: two tasks for the app and the workers, a managed database and a managed broker, plus the control plane and a load balancer that bill while idle. The most expensive of the three at this size, and the bill grows per service. |
| **Scaling** | None. One app process, one database, vertical only. The measured 99.967/s was reached on one worker. | Resize the VM; add machines behind a load balancer by hand, which needs the connection pool and the shared biller state that are not built yet. | Task count and autoscaling rules per service; the database and broker scale on their own plans. The only option here that scales the workers independently of the API. |
| **Risk** | A laptop that sleeps is a system that is down. No backup, no TLS, secrets in a local `.env` that is git-ignored, no monitoring. Right for grading and demos, not for customers. | You own the operating system, patching, backups and the firewall. One machine is a single point of failure, and a lost disk is a lost wallet database unless backups are configured and tested. | Least operational work and the best failure behaviour: a task that dies is replaced, and the managed database has its own backups. The cost is cloud-specific configuration, IAM, and a bill that is harder to predict. |
| **Deploy and rollback** | `./scripts/setup.sh` then `./scripts/deploy.sh`: build the commit's image, migrate, health check, roll back to the previous image if `/health` does not come up. Proven by `scripts/rollback-proof.sh`, which deploys a container that cannot start. | The same two scripts, unchanged, on a runner that keeps its disk between jobs, so `.deploy/live_sha` and the previous images are still there to roll back to. | A new task definition per image tag, with the orchestrator keeping the previous revision; rollback is a revision switch. The scripts in this repository would not be used. |
| **Fit for this project** | What was built and graded: reproducible, offline, no credentials, the same path a teammate runs. | The first step a real deployment would take, and the one the README documents (`runs-on: self-hosted`). | The step after that, once more than one team depends on it. |

## What this means for the deployment we have

The deploy job in `.github/workflows/ci.yml` runs on a GitHub-hosted runner. That
proves the deploy, the health check and the rollback on every push to `main`, but
the runner is thrown away when the job ends, so the stack does not stay up and
the first deploy on a fresh runner has no previous image to roll back to. The
README documents the one-line change to a self-hosted runner, which is the VM
option in the table: the scripts, the health check and the rollback then keep
working on a machine that persists.

Migrations are forward only (`scripts/migrate.py` has `up` and `status`). A
rollback restores the previous image, not the previous schema, which is why the
migrations in this repository only add tables, columns and rows.
