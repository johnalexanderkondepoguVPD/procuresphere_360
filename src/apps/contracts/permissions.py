from rest_framework import permissions

from apps.accounts.models import Role


class IsLegalManager(permissions.BasePermission):
    """
    Allows access only to users with LEGAL_MGR role or SUPER_ADMIN.
    """

    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False
        if request.user.is_superuser:
            return True
        role_code = getattr(request.user, "role_code", None) or (
            request.user.role.code if getattr(request.user, "role", None) else None
        )
        return role_code in [Role.LEGAL_MGR, Role.SUPER_ADMIN]

    def has_object_permission(self, request, view, obj):
        return self.has_permission(request, view)


class IsNotAuditor(permissions.BasePermission):
    """
    Prevents Compliance Auditors (strictly read-only role) from performing state changes or write operations.
    """

    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False
        if request.user.is_superuser:
            return True
        if request.method in permissions.SAFE_METHODS:
            return True
        role_code = getattr(request.user, "role_code", None) or (
            request.user.role.code if getattr(request.user, "role", None) else None
        )
        return role_code != Role.AUDITOR

    def has_object_permission(self, request, view, obj):
        return self.has_permission(request, view)


class CanManageContract(permissions.BasePermission):
    """
    Permission required to create, amend, or update core contract structure:
    Legal Manager and Super Admin (per docs/rbac_matrix.md: LEGAL_MGR = CRUA, no DELETE;
    PROC_MGR = Read-only on contract authoring/lifecycle writes, Delete = SUPER_ADMIN only).
    """

    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False
        if request.user.is_superuser:
            return True
        if request.method in permissions.SAFE_METHODS:
            return True
        role_code = getattr(request.user, "role_code", None) or (
            request.user.role.code if getattr(request.user, "role", None) else None
        )
        if getattr(view, "action", None) == "destroy" or request.method == "DELETE":
            return role_code in [Role.SUPER_ADMIN, Role.LEGAL_MGR]
        return role_code in [
            Role.SUPER_ADMIN,
            Role.LEGAL_MGR,
        ]

    def has_object_permission(self, request, view, obj):
        if not request.user or not request.user.is_authenticated:
            return False
        if request.user.is_superuser:
            return True
        role_code = getattr(request.user, "role_code", None) or (
            request.user.role.code if getattr(request.user, "role", None) else None
        )
        if getattr(view, "action", None) == "destroy" or request.method == "DELETE":
            return role_code == Role.SUPER_ADMIN or (
                role_code == Role.LEGAL_MGR and getattr(obj, "status", None) == "DRAFT"
            )
        return self.has_permission(request, view)


class CanBusinessApproveContract(permissions.BasePermission):
    """
    Permission required for business approval of contracts:
    Procurement Manager, Department Approver, or Super Admin.
    """

    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False
        if request.user.is_superuser:
            return True
        role_code = getattr(request.user, "role_code", None) or (
            request.user.role.code if getattr(request.user, "role", None) else None
        )
        return role_code in [Role.PROC_MGR, Role.DEPT_APPROVER, Role.SUPER_ADMIN]

    def has_object_permission(self, request, view, obj):
        return self.has_permission(request, view)


class CanRenewOrTerminateContract(permissions.BasePermission):
    """
    Permission required for renewal or termination of contracts:
    Legal Manager or Super Admin (per docs/rbac_matrix.md).
    """

    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False
        if request.user.is_superuser:
            return True
        role_code = getattr(request.user, "role_code", None) or (
            request.user.role.code if getattr(request.user, "role", None) else None
        )
        return role_code in [Role.LEGAL_MGR, Role.SUPER_ADMIN]

    def has_object_permission(self, request, view, obj):
        return self.has_permission(request, view)


class CanViewContract(permissions.BasePermission):
    """
    RBAC permission for viewing contracts:
    - Super Admin, Legal Mgr, Proc Mgr, Proc Exec, Finance/AP, Auditor: View all
    - Vendor User: View only vendor's contracts
    - Contract Owner: View owned contracts
    - Requesters, Department Approvers, and Stores Receivers have no access per RBAC matrix
    """

    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False
        if request.user.is_superuser:
            return True
        role_code = getattr(request.user, "role_code", None) or (
            request.user.role.code if getattr(request.user, "role", None) else None
        )
        if role_code in [Role.REQUESTER, Role.DEPT_APPROVER, Role.STORES_RECEIVER]:
            return False
        if role_code == Role.VENDOR_USER:
            return request.method in permissions.SAFE_METHODS
        return role_code in [
            Role.SUPER_ADMIN,
            Role.LEGAL_MGR,
            Role.PROC_MGR,
            Role.PROC_EXEC,
            Role.FINANCE_AP,
            Role.AUDITOR,
        ]

    def has_object_permission(self, request, view, obj):
        if not request.user or not request.user.is_authenticated:
            return False
        if request.user.is_superuser:
            return True
        role_code = getattr(request.user, "role_code", None) or (
            request.user.role.code if getattr(request.user, "role", None) else None
        )

        if role_code in [Role.REQUESTER, Role.DEPT_APPROVER, Role.STORES_RECEIVER]:
            return False

        if role_code in [
            Role.SUPER_ADMIN,
            Role.LEGAL_MGR,
            Role.PROC_MGR,
            Role.PROC_EXEC,
            Role.FINANCE_AP,
            Role.AUDITOR,
        ]:
            return True

        if role_code == Role.VENDOR_USER:
            vendor = getattr(request.user, "vendor", None)
            return vendor is not None and obj.vendor_id == vendor.id

        return obj.contract_owner_id == request.user.id
