# The VM for Temporal and the worker: a size with free monthly hours on Azure
# for Students, running as the worker's identity, so it holds exactly the
# worker's permissions. Its data disk is a separate resource that outlives it,
# because that disk is Temporal's database.

locals {
  # Named here, created in apps.tf: the worker's env needs the id, and the
  # job does not depend on the VM, so there is no cycle either way.
  sandbox_job_name = "${local.name}-sandbox"
  sandbox_job_id   = "${azurerm_resource_group.main.id}/providers/Microsoft.App/jobs/${local.sandbox_job_name}"
}

resource "azurerm_network_interface" "vm" {
  name                = "${local.name}-vm"
  location            = azurerm_resource_group.main.location
  resource_group_name = azurerm_resource_group.main.name
  tags                = local.tags

  ip_configuration {
    name                          = "primary"
    subnet_id                     = azurerm_subnet.vm.id
    private_ip_address_allocation = "Dynamic"
    public_ip_address_id          = azurerm_public_ip.vm.id
  }
}

resource "azurerm_linux_virtual_machine" "temporal" {
  name                            = "${local.name}-temporal"
  location                        = azurerm_resource_group.main.location
  resource_group_name             = azurerm_resource_group.main.name
  size                            = var.vm_size
  admin_username                  = "azureuser"
  disable_password_authentication = true
  network_interface_ids           = [azurerm_network_interface.vm.id]
  tags                            = local.tags

  admin_ssh_key {
    username   = "azureuser"
    public_key = var.ssh_public_key
  }

  # 64 GB Premium SSD is a P6, the size the free disk allowance covers.
  os_disk {
    caching              = "ReadWrite"
    storage_account_type = "Premium_LRS"
    disk_size_gb         = 64
  }

  source_image_reference {
    publisher = "Canonical"
    offer     = "ubuntu-24_04-lts"
    sku       = "server"
    version   = "latest"
  }

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.main["worker"].id]
  }

  # A change here recreates the VM; the data disk, and so Temporal's history,
  # survives it.
  custom_data = base64encode(templatefile("${path.module}/vm-cloud-init.yaml", {
    worker_client_id = azurerm_user_assigned_identity.main["worker"].client_id
    vault            = azurerm_key_vault.main.name
    account          = azurerm_storage_account.main.name
    sandbox_job      = local.sandbox_job_id
    github_app_id    = var.github_app_id
    model            = var.model
    model_key_env    = local.model_key_env
    post_comments    = var.post_comments ? "1" : "0"
    temporal_image   = local.image.temporal
    app_image        = local.image.app
  }))

  # The worker reads its secrets and blobs on first boot; its roles must exist
  # by then (fetch-secrets.sh also retries while they propagate).
  depends_on = [
    azurerm_role_assignment.secret_reader,
    azurerm_role_assignment.worker_blobs,
    azurerm_role_assignment.worker_delegates,
  ]
}

resource "azurerm_managed_disk" "data" {
  name                 = "${local.name}-data"
  location             = azurerm_resource_group.main.location
  resource_group_name  = azurerm_resource_group.main.name
  storage_account_type = "Premium_LRS"
  create_option        = "Empty"
  disk_size_gb         = 64
  tags                 = local.tags

  # Temporal's database. Tearing everything down means removing this first,
  # on purpose (see README.md).
  lifecycle {
    prevent_destroy = true
  }
}

# Caching off: the disk holds a database, and a write it acknowledged must be
# on the disk.
resource "azurerm_virtual_machine_data_disk_attachment" "data" {
  managed_disk_id    = azurerm_managed_disk.data.id
  virtual_machine_id = azurerm_linux_virtual_machine.temporal.id
  lun                = 0
  caching            = "None"
}
