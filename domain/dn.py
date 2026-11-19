"""Distinguished-name helpers shared by the AD modules (pure functions, unit-tested)."""


def domain_dn(domain: str) -> str:
    """'ad.acme.edu' -> 'DC=ad,DC=acme,DC=edu'."""
    return ",".join(f"DC={p}" for p in domain.split("."))


def ou_dn(ou_path: str, base_dn: str) -> str:
    """
    'CorporateOffice/Users/SecTest' (root first, as written in the config) ->
    'OU=SecTest,OU=Users,OU=CorporateOffice,<base_dn>'  (leaf first, as AD expects).
    An empty path is just the base.
    """
    parts = [p for p in (ou_path or "").split("/") if p]
    if not parts:
        return base_dn
    return ",".join(f"OU={p}" for p in reversed(parts)) + "," + base_dn
