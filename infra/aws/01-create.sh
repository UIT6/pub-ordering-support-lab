#!/usr/bin/env bash
# Builds the lab: its own VPC and public subnet, a security group that only lets
# your IP reach the Tabs API, an IAM role for Session Manager and CloudWatch, and
# one t4g.small instance that installs and starts the stack on first boot.
# No SSH key and no port 22: you get a shell through Systems Manager Session Manager.
#
# Usage (in CloudShell): MY_IP=<your laptop's public IP> ./01-create.sh
#   find MY_IP by opening https://checkip.amazonaws.com on your laptop.
. "$(dirname "$0")/config.sh"
: "${MY_IP:?set MY_IP to your laptop public IP (https://checkip.amazonaws.com)}"
[ -z "${INSTANCE_ID:-}" ] || { say "already created ($INSTANCE_ID). Run 99-teardown.sh first."; exit 1; }

say "network: VPC, public subnet, internet gateway, route table"
save VPC_ID "$(aws ec2 create-vpc --cidr-block 10.20.0.0/16 --tag-specifications "$(tags vpc vpc)" --query Vpc.VpcId --output text)"
aws ec2 modify-vpc-attribute --vpc-id "$VPC_ID" --enable-dns-hostnames
save SUBNET_ID "$(aws ec2 create-subnet --vpc-id "$VPC_ID" --cidr-block 10.20.1.0/24 \
  --availability-zone "${AWS_REGION}a" --tag-specifications "$(tags subnet public)" --query Subnet.SubnetId --output text)"
aws ec2 modify-subnet-attribute --subnet-id "$SUBNET_ID" --map-public-ip-on-launch
save IGW_ID "$(aws ec2 create-internet-gateway --tag-specifications "$(tags internet-gateway igw)" --query InternetGateway.InternetGatewayId --output text)"
aws ec2 attach-internet-gateway --internet-gateway-id "$IGW_ID" --vpc-id "$VPC_ID"
save RTB_ID "$(aws ec2 create-route-table --vpc-id "$VPC_ID" --tag-specifications "$(tags route-table public)" --query RouteTable.RouteTableId --output text)"
aws ec2 create-route --route-table-id "$RTB_ID" --destination-cidr-block 0.0.0.0/0 --gateway-id "$IGW_ID" > /dev/null
save RTB_ASSOC "$(aws ec2 associate-route-table --route-table-id "$RTB_ID" --subnet-id "$SUBNET_ID" --query AssociationId --output text)"

say "security group: TCP 8104 (Tabs API) and 8101 (order stub) from $MY_IP/32 only"
save SG_ID "$(aws ec2 create-security-group --group-name "$TAG-sg" --description 'pub-lab: Tabs API from my IP only' \
  --vpc-id "$VPC_ID" --tag-specifications "$(tags security-group sg)" --query GroupId --output text)"
for port in 8104 8101; do
  aws ec2 authorize-security-group-ingress --group-id "$SG_ID" --protocol tcp --port "$port" --cidr "$MY_IP/32" > /dev/null
done
save MY_IP "$MY_IP"

say "IAM role for Session Manager and the CloudWatch agent"
aws iam create-role --role-name "$TAG-ec2" --assume-role-policy-document \
  '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"ec2.amazonaws.com"},"Action":"sts:AssumeRole"}]}' > /dev/null
aws iam attach-role-policy --role-name "$TAG-ec2" --policy-arn arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore
aws iam attach-role-policy --role-name "$TAG-ec2" --policy-arn arn:aws:iam::aws:policy/CloudWatchAgentServerPolicy
aws iam create-instance-profile --instance-profile-name "$TAG-ec2" > /dev/null
aws iam add-role-to-instance-profile --instance-profile-name "$TAG-ec2" --role-name "$TAG-ec2"
save ROLE "$TAG-ec2"

say "log groups with 3-day retention"
for g in /pub-lab/app /pub-lab/backup /pub-lab/setup; do
  aws logs create-log-group --log-group-name "$g" 2>/dev/null || true
  aws logs put-retention-policy --log-group-name "$g" --retention-in-days 3
done

say "waiting for the instance profile to propagate"
sleep 15
AMI=$(aws ssm get-parameter --name /aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64 --query Parameter.Value --output text)
sed -e "s#__REPO_URL__#$REPO_URL#" -e "s#__REGION__#$AWS_REGION#" "$(dirname "$0")/user-data.sh" > /tmp/pub-lab-user-data.sh

say "launching $INSTANCE_TYPE"
save INSTANCE_ID "$(aws ec2 run-instances --image-id "$AMI" --instance-type "$INSTANCE_TYPE" \
  --subnet-id "$SUBNET_ID" --security-group-ids "$SG_ID" --iam-instance-profile Name="$TAG-ec2" \
  --metadata-options HttpTokens=required \
  --block-device-mappings 'DeviceName=/dev/xvda,Ebs={VolumeSize=12,VolumeType=gp3,DeleteOnTermination=true}' \
  --user-data file:///tmp/pub-lab-user-data.sh \
  --tag-specifications "$(tags instance app)" "$(tags volume root)" \
  --query 'Instances[0].InstanceId' --output text)"
aws ec2 wait instance-running --instance-ids "$INSTANCE_ID"
IP=$(aws ec2 describe-instances --instance-ids "$INSTANCE_ID" --query 'Reservations[0].Instances[0].PublicIpAddress' --output text)
say "instance $INSTANCE_ID running at $IP"
say "setup takes about 5-8 minutes. Then, on your laptop: scripts/smoke_test.sh $IP"
say "shell on the instance: aws ssm start-session --target $INSTANCE_ID"
