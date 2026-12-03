# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""Keep model, task, lease and redispatch budgets ordered for long document reviews."""

MODEL_CONNECT_TIMEOUT_SECONDS = 10
MODEL_READ_TIMEOUT_SECONDS = 360
EXECUTION_TIMEOUT_SECONDS = 420
LEASE_SECONDS = 480
REDISPATCH_SECONDS = 540
