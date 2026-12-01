# One user-assigned identity per caller, each holding only what that caller
# uses (roles.tf, github.tf). The sandbox has none, on purpose.

resource "azurerm_user_assigned_identity" "main" {
  for_each            = toset(["api", "worker", "deployer", "gate"])
  name                = "${local.name}-${each.key}"
  location            = azurerm_resource_group.main.location
  resource_group_name = azurerm_resource_group.main.name
  tags                = local.tags
}
