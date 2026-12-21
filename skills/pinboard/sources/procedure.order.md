Save only an explicit human priority decision through `pinboard_order`. Put exact roots, `order`, and trusted `actor_task_id` and `actor_host_id` inside `request`.

For complete replacement, set `order.schema` to `pinboard-live-order/v1`. Follow `pinboard_overview` through a null continuation at one `queue_revision` and use the complete ordered IDs as `order.expected_order`. Supply the complete authorized permutation as `order.requested_order`. Preserve the relative order of items the human left unmentioned unless the decision explicitly changes it.

For relative placement, set `order.schema` to `pinboard-live-order-place/v1`. Submit an ordered batch of distinct live items. Choose `top`, `bottom`, `before`, or `after` for each. A `before` or `after` anchor must be live and outside the moved set. Moves sharing a gap keep request order.

After a stale rejection, refresh current queue facts and reconcile with the same human decision. For replacement, repeat the complete overview traversal. On a committed warning, keep the receipt and follow the exact CLI view repair in the result. A fresh complete overview verifies current order. After a lost reply, even the expected final order leaves caller commitment unresolved because a valid no-op can leave the order unchanged. Never blindly replay the mutation.
