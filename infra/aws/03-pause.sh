#!/usr/bin/env bash
# Stop the instance between lab sessions (compute stops billing; the 12 GB disk
# still costs roughly USD 1 a month). Start again with 04-resume.sh.
. "$(dirname "$0")/config.sh"
aws ec2 stop-instances --instance-ids "$INSTANCE_ID" > /dev/null
aws ec2 wait instance-stopped --instance-ids "$INSTANCE_ID"
say "stopped $INSTANCE_ID"
