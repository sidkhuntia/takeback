-- Mail goes to the gateway, under a name that boot.sh writes to /etc/hosts.
insert into ir_mail_server (name, smtp_host, smtp_port, smtp_encryption, smtp_authentication, active, sequence)
values ('Take-back', 'takeback-gateway', 25, 'none', 'login', true, 1);

-- A finished delivery emails the customer, as shops set it up. The offer to send text messages costs credits, so it is off.
update res_company set stock_move_email_validation = true, stock_move_sms_validation = false,
  has_received_warning_stock_sms = true;

-- The image has no PDF tool: the delivery email goes out without its slip attached.
delete from mail_template_ir_actions_report_rel
where mail_template_id = (select res_id from ir_model_data where module = 'stock' and name = 'mail_template_data_delivery_confirmation');

-- Loading the demo data tried to send mail before there was a server for it. Those failures are no part of the office.
delete from mail_mail where state = 'exception';
update mail_notification set notification_status = 'sent', failure_type = null, failure_reason = null
where notification_status = 'exception';

-- Old values are part of the log too, so a change can be shown as "from this to that".
do $$ declare t text; begin
  for t in select tablename from pg_tables where schemaname = 'public' loop
    execute format('alter table %I replica identity full', t);
  end loop;
end $$;
vacuum analyze;
select pg_create_logical_replication_slot('takeback', 'test_decoding');
