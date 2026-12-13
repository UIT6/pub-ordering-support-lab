# AWS part of the lab

Run these in **AWS CloudShell** (console, top bar). The scripts use the region CloudShell is in; the lab was run in eu-north-1 (Stockholm), because the new account was not allowed to use eu-west-1.
CloudShell is already signed in, so no access keys are created or stored anywhere.

```bash
git clone https://github.com/UIT6/pub-ordering-support-lab && cd pub-ordering-support-lab/infra/aws
ALERT_EMAIL=you@example.com ./00-budget.sh      # USD 5 budget with email alerts. Do this first.
MY_IP=<your laptop IP> ./01-create.sh          # VPC, security group, IAM role, one t4g.small
ALERT_EMAIL=you@example.com ./02-alarms.sh      # disk and status-check alarms by email
./03-pause.sh / ./04-resume.sh                  # stop between sessions, start again
./fault-01-sg-blocked.sh inject | recover       # incident 1
./99-teardown.sh                                 # delete everything when the evidence is saved
```

Get a shell on the instance (no SSH key, no port 22): `aws ssm start-session --target <instance id>`,
then `sudo su - ec2-user && cd /opt/lab`. Incidents 2-4 run there: `lab/faults/0N-*.sh inject | recover`.

## What it costs (eu-west-1, approximate; check the AWS pricing pages)

| Item | When it is charged |
|---|---|
| t4g.small instance | only while running |
| Public IPv4 address | only while running |
| 12 GB gp3 disk | while the instance exists, running or stopped (about USD 1/month) |
| CloudWatch: 2 custom metrics, 2 alarms, logs | small; deleted at teardown |

Plan: two or three sessions of a few hours, pausing in between, then teardown.
Expected total: a few US dollars. The USD 5 budget emails you well before that is exceeded.

Never left running by these scripts: NAT gateways, load balancers, RDS, Elastic IPs.

## Notes from the first run (2026-12-13)

- **Region blocked by policy.** The new account's organisation policy (a service control policy)
  denies EC2 in eu-west-1. CloudShell opened in eu-north-1, so the scripts created everything
  there. The error message names the policy; the fix is to use an allowed region, not to work around it.
- **Wrong IP.** The first smoke test used the laptop's public IP instead of the instance's and
  timed out. The instance IP comes from `aws ec2 describe-instances`, not from checkip.
- **Placeholders.** `<ip>` in instructions means "replace the whole thing including the brackets";
  zsh treats `<` as a redirect.
