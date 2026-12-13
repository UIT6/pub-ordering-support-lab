#!/usr/bin/env bash
# Incident 1: a security-group change blocks the Tabs API.
#
# Hypothesis: with the 8104 rule removed, requests from the laptop hang until they
# time out (the security group drops packets silently), unlike a stopped service,
# which is refused at once. On the instance itself, curl localhost:8104/ready still
# answers 200, which points the investigation at the network, not the application.
#
# Usage (CloudShell): ./fault-01-sg-blocked.sh inject | recover
. "$(dirname "$0")/config.sh"
: "${SG_ID:?run 01-create.sh first}"
case "${1:-}" in
  inject)
    aws ec2 revoke-security-group-ingress --group-id "$SG_ID" --protocol tcp --port 8104 --cidr "$MY_IP/32"
    say "rule for 8104 from $MY_IP removed. On your laptop: curl -v --max-time 10 http://<ip>:8104/ready" ;;
  recover)
    aws ec2 authorize-security-group-ingress --group-id "$SG_ID" --protocol tcp --port 8104 --cidr "$MY_IP/32" > /dev/null
    say "rule restored"; aws ec2 describe-security-groups --group-ids "$SG_ID" \
      --query 'SecurityGroups[0].IpPermissions[].{port:FromPort,cidr:IpRanges[0].CidrIp}' --output table ;;
  *) echo "usage: $0 inject | recover"; exit 2 ;;
esac
