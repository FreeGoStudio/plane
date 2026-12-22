# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

from django.urls import path
from .prototype_api import (
    PrototypePortal,
    PrototypeProject,
    PrototypeBuilds,
    PrototypeBranchPreview,
    PrototypeBuildPreview,
)

from .prototype_reviews import Candidates, Review
from .prototype_push import Push

urlpatterns = [
    path("push/<uuid:repository_id>/", Push.as_view()),
    path("projects/<uuid:project_id>/issues/<uuid:issue_id>/", Candidates.as_view()),
    path("projects/<uuid:project_id>/reviews/<uuid:review_id>/", Review.as_view()),
    path("", PrototypePortal.as_view()),
    path("projects/<uuid:project_id>/", PrototypeProject.as_view()),
    path("projects/<uuid:project_id>/status/", PrototypeBuilds.as_view()),
    path("projects/<uuid:project_id>/branches/<str:key>/", PrototypeBranchPreview.as_view()),
    path("projects/<uuid:project_id>/builds/<uuid:build_id>/", PrototypeBuildPreview.as_view()),
    path("projects/<uuid:project_id>/builds/<uuid:build_id>/assets/<path:asset>", PrototypeBuildPreview.as_view()),
]
