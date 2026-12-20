# Workflow graph

Generated from the compiled LangGraph. Regenerate with `uv run procurement-worker graph`.

```mermaid
---
config:
  flowchart:
    curve: linear
---
graph TD;
	__start__([<p>__start__</p>]):::first
	intake_invoice(intake_invoice)
	validate_invoice(validate_invoice)
	fetch_purchase_order(fetch_purchase_order)
	validate_purchase_order(validate_purchase_order)
	reconcile_records(reconcile_records)
	classify_result(classify_result)
	investigate_discrepancy(investigate_discrepancy)
	route_for_review(route_for_review)
	human_review(human_review)
	await_information(await_information)
	execute_approved_action(execute_approved_action)
	await_action_reconciliation(await_action_reconciliation)
	write_audit_event(write_audit_event)
	complete_workflow(complete_workflow)
	handle_failure(handle_failure)
	__end__([<p>__end__</p>]):::last
	__start__ --> intake_invoice;
	await_action_reconciliation -.-> execute_approved_action;
	await_action_reconciliation -.-> handle_failure;
	await_action_reconciliation -.-> write_audit_event;
	await_information --> validate_invoice;
	classify_result -.-> investigate_discrepancy;
	classify_result -.-> route_for_review;
	classify_result -.-> write_audit_event;
	execute_approved_action -.-> await_action_reconciliation;
	execute_approved_action -.-> fetch_purchase_order;
	execute_approved_action -.-> handle_failure;
	execute_approved_action -.-> write_audit_event;
	fetch_purchase_order -.-> route_for_review;
	fetch_purchase_order -.-> validate_purchase_order;
	human_review -.-> await_information;
	human_review -.-> execute_approved_action;
	human_review -.-> handle_failure;
	human_review -.-> validate_invoice;
	human_review -.-> write_audit_event;
	intake_invoice --> validate_invoice;
	investigate_discrepancy --> route_for_review;
	reconcile_records --> classify_result;
	route_for_review --> human_review;
	validate_invoice -.-> fetch_purchase_order;
	validate_invoice -.-> handle_failure;
	validate_invoice -.-> route_for_review;
	validate_purchase_order -.-> reconcile_records;
	validate_purchase_order -.-> route_for_review;
	write_audit_event --> complete_workflow;
	complete_workflow --> __end__;
	handle_failure --> __end__;
	classDef default fill:#f2f0ff,line-height:1.2
	classDef first fill-opacity:0
	classDef last fill:#bfb6fc

```
