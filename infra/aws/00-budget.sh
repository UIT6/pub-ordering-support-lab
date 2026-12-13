#!/usr/bin/env bash
# Creates a USD 5 monthly cost budget that emails you at 50%, 80% and 100% (actual)
# and when the forecast passes 100%. Run this before anything else.
# Usage: ALERT_EMAIL=you@example.com ./00-budget.sh
. "$(dirname "$0")/config.sh"
: "${ALERT_EMAIL:?set ALERT_EMAIL=your email}"
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)

notif() {  # type threshold
  printf '{"Notification":{"NotificationType":"%s","ComparisonOperator":"GREATER_THAN","Threshold":%s,"ThresholdType":"PERCENTAGE"},"Subscribers":[{"SubscriptionType":"EMAIL","Address":"%s"}]}' "$1" "$2" "$ALERT_EMAIL"
}
aws budgets create-budget --account-id "$ACCOUNT" \
  --budget '{"BudgetName":"pub-lab-5usd","BudgetLimit":{"Amount":"5","Unit":"USD"},"TimeUnit":"MONTHLY","BudgetType":"COST"}' \
  --notifications-with-subscribers "[$(notif ACTUAL 50),$(notif ACTUAL 80),$(notif ACTUAL 100),$(notif FORECASTED 100)]"
say "budget pub-lab-5usd created; alerts go to $ALERT_EMAIL"
