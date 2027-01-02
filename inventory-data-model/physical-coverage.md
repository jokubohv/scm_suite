# Physical table coverage

Every one of the 87 inventory-core tables is mapped to one logical entity in `inventory-data-model.json`. The model is logical; this is the as-built physical map.

| Entity | Physical tables |
|---|---|
| Item | `item_master.item`, `item_master.assembly_tracking`, `item_master.item_accounting`, `item_master.item_alias`, `item_master.item_barcode`, `item_master.item_matrix_member`, `item_master.item_matrix_option`, `item_master.item_matrix_option_value`, `item_master.item_purchasing`, `item_master.item_related`, `item_master.item_sales`, `item_master.kit_group_member` |
| ItemType | `item_master.item_type_definition` |
| ItemCategory | `item_master.item_category`, `item_master.item_category_member` |
| UnitOfMeasure | `item_master.uom`, `item_master.uom_type`, `item_master.uom_conversion` |
| ItemUom | `item_master.item_uom` |
| ItemInventoryPolicy | `item_master.item_inventory` |
| ItemLocationPolicy | `item_master.item_location`, `item_master.item_bin` |
| Location | `traceability.location` |
| Zone | `traceability.zone` |
| Bin | `traceability.bin` |
| InventoryStatus | `traceability.inventory_status` |
| Lot | `traceability.lot` |
| Serial | `traceability.serial_number` |
| SerialEvent | `traceability.serial_number_history` |
| InventoryTransaction | `inventory_ledger.inventory_transaction` |
| InventoryTransactionLine | `inventory_ledger.inventory_transaction_line` |
| InventoryTransactionDetail | `inventory_ledger.inventory_transaction_detail` |
| InventoryBalance | `inventory_ledger.inventory_balance` |
| InventoryBalanceBin | `inventory_ledger.inventory_balance_bin` |
| InventoryBalanceLot | `inventory_ledger.inventory_balance_lot` |
| InventoryInTransit | `inventory_ledger.inventory_in_transit` |
| InventoryCommitment | `inventory_ledger.inventory_commitment` |
| CommitmentAllocation | `inventory_ledger.inventory_commitment_allocation` |
| InventoryAdjustment | `inventory_ledger.inventory_adjustment`, `inventory_ledger.inventory_adjustment_line` |
| InventoryTransfer | `inventory_ledger.inventory_transfer`, `inventory_ledger.inventory_transfer_line` |
| TransferOrder | `inventory_ledger.transfer_order`, `inventory_ledger.transfer_order_line`, `inventory_ledger.transfer_order_stage_link` |
| InventoryWorksheet | `inventory_ledger.inventory_worksheet`, `inventory_ledger.inventory_worksheet_line` |
| InventoryDistribution | `inventory_ledger.inventory_distribution`, `inventory_ledger.inventory_distribution_line` |
| ImportBatch | `inventory_ledger.import_batch`, `inventory_ledger.import_batch_row` |
| InventoryReasonCode | `inventory_ledger.inventory_reason_code` |
| CountPlan | `counts.count_plan`, `counts.count_plan_filter` |
| InventoryCount | `counts.inventory_count` |
| InventoryCountLine | `counts.inventory_count_line` |
| CountSnapshot | `counts.inventory_count_snapshot` |
| CountRecount | `counts.inventory_count_recount` |
| ItemCost | `costing.item_cost` |
| CostLayer | `costing.cost_layer` |
| CostLayerConsumption | `costing.cost_layer_consumption` |
| CostLedgerEntry | `costing.cost_ledger_entry` |
| LocationCostingGroup | `costing.location_costing_group`, `costing.location_costing_group_member` |
| CostVersion | `costing.cost_version` |
| StandardCost | `costing.standard_cost`, `costing.planned_standard_cost`, `costing.cost_rollup_run`, `costing.cost_rollup_line` |
| CostRevaluation | `costing.cost_revaluation`, `costing.cost_revaluation_line` |
| LandedCost | `costing.landed_cost`, `costing.landed_cost_line`, `costing.landed_cost_allocation`, `costing.estimated_landed_cost_template`, `costing.estimated_landed_cost_template_line` |
| CogsAdjustment | `costing.cogs_adjustment`, `costing.cogs_adjustment_line` |
| CostVariance | `costing.cost_variance` |
| CostCategory | `costing.cost_category`, `costing.cost_template`, `costing.cost_template_line` |
| ConsignmentAgreement | `consigned.consignment_agreement`, `consigned.consignment_agreement_item` |
| ConsignmentOwnershipTransfer | `consigned.consignment_ownership_transfer`, `consigned.consignment_ownership_transfer_line` |
| ConsignmentConsumption | `consigned.consignment_consumption` |

**Covered:** 87 / 87 core tables.
