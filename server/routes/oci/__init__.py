"""Oracle Cloud (OCI) API routes."""

from flask import Blueprint

oci_bp = Blueprint('oci', __name__)

from . import oci_routes  # noqa: E402, F401
