# KB-001: The API is unreachable from outside, but the server looks fine

**Applies to:** Tabs & Payments on EC2

## Symptoms
- Clients wait and then fail; the browser or app spins.
- Monitoring that runs **on** the instance (`/ready`, container health) is green.

## Quick checks (in order)
1. **How does it fail?** `curl -v --max-time 10 http://<ip>:<port>/health`
   - *Timed out*: packets are dropped. Suspect a security group, network ACL, route or wrong IP.
   - *Connection refused* at once: the host answered, but nothing listens on that port. Suspect the
     service or its port mapping (see INC-000).
   - *HTTP error code*: the network is fine; look at the application.
2. **Is it the right IP?** The public IP changes after every stop/start. Check it with
   `aws ec2 describe-instances --instance-ids <id> --query 'Reservations[0].Instances[0].PublicIpAddress'`.
   (On the first lab run, a test was pointed at the laptop's own IP by mistake.)
3. **Does another port on the same instance answer?** If yes, the instance and route are fine.
4. **Does it work from inside?** `aws ssm start-session --target <id>`, then `curl localhost:<port>/ready`.
5. **Security group inbound rules:** is the port open to the client's current IP? Home IPs change too.

## Fix
- Missing rule: add TCP `<port>` from the client's `/32`. Never open it to `0.0.0.0/0` as a shortcut.
- Client IP changed: `NEW_MY_IP=<ip> ./04-resume.sh` updates the rules.

## How to confirm it is fixed
`curl` from outside returns 200 within a second.

## When to escalate
If the rule is present and correct but traffic still times out: check the subnet's network ACL and
route table, and whether the account's policies block the region or service (see the deployment notes).
