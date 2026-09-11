from flask import (
    Blueprint,
    abort,
    render_template,
)
from flask_login import login_required

from app.services.organizations import (
    can_manage_members,
    get_current_organization,
)
from app.services.subscription_service import get_access_decision
from app.services.plan_capacity import get_organization_plan


settings_bp = Blueprint(
    "settings",
    __name__,
)


@settings_bp.route("/settings")
@login_required
def settings():
    organization = get_current_organization()

    if not organization:
        abort(403)

    return render_template(
        "settings.html",
        organization=organization,
        current_plan=get_organization_plan(organization),
        subscription_access=get_access_decision(organization),
        can_manage=can_manage_members(None, organization),
    )
