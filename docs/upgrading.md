# Upgrading a QOTA site

Keep the same application revision on the web processes, workers and scheduler.
Review the [release notes](../.github/release-notes/) for the versions being
crossed. Check that each installed integration supports the destination
modules, permissions and document fields.

## Prepare a recoverable upgrade

1. Back up the database, public and private files, configuration and encryption
   key together. Retain the previous application revisions. Verify restoration
   on a separate, isolated site with outbound communications disabled.
2. Record balances and counts by contract, period and source document. Include
   unpaid and cancelled bills, payment allocations, remaining advances,
   refinancing principal, expense vouchers and outstanding service orders.
   Record the currency and precision, active roles and custom permissions.
3. Check the billing calendar, primary service label, category names, rates and
   currency configuration. Resolve ambiguous duplicate identifiers and monetary
   precision conflicts from source evidence. Record any business decisions
   separately from the schema upgrade.
4. Rehearse with the exact candidate. Prevent concurrent writes and pause
   scheduled work during the change. Install dependencies, build assets and
   compile translations for the target revision. Docker images already contain
   their assets. Run the migration explicitly from the Bench directory.

   ```bash
   bench --site <site> migrate
   ```

## Moving from contract-level billing to contracted services

Before schema synchronization QOTA captures the original service settings,
discount eligibility and evidence of advances applied outside monthly fees.
After synchronization the registered patches convert contracts and service
history, rates and discounts, receipts and financing, service charges and
orders, then bills and readings. They reapply proven releases only to eligible
monthly debt for the same contract and period. They import expense vouchers
and verify historical relationships and balances before clearing temporary
migration data.

Historical receipts preserve the observed payment method. A recorded transfer
or check alone does not establish bank clearance. Migrated expenses do not
create new cash movements. Unknown service intervals require evidence before
issuing affected bills. Avoid entering an opening debt for an amount already
represented by an imported obligation.

## Verify before allowing operations

- Compare original and converted obligations, receipts, available advances,
  restricted balances and refinancing schedules at the configured precision.
  Check each discrepancy at the source, even when aggregate balances match.
- Verify service dates, readings, open orders, archived incidents, expense
  evidence and file access. Confirm that migration created no retroactive
  Treasury entries. Review the new module roles, custom permissions,
  workflows, service policies and bank references.
- Run the same migration again on the isolated site. Confirm that the patch
  history, business records and balances remain stable. A fresh installation
  can record patches as completed without running their conversion bodies.
- If a required check fails, keep writes suspended. Preserve diagnostics and
  restore the matching database, files and application revisions before
  repeating the rehearsal. Never edit Patch Log or skip a failing financial
  patch. Keep discretionary waivers, exclusions and corrections in separately
  authorized business operations.
- After successful rehearsal and approval, repeat the validated procedure
  with a current backup. Check collection access, scheduled jobs, workers and
  reports before restoring normal operation.
