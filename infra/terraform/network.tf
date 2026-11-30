# One private network. Cloud SQL and the Temporal VM have no public address;
# Cloud Run reaches them through Direct VPC egress on the `run` subnet.

resource "google_compute_network" "vpc" {
  name                    = local.name
  auto_create_subnetworks = false
  depends_on              = [google_project_service.enabled]
}

resource "google_compute_subnetwork" "run" {
  name                     = "${local.name}-run"
  network                  = google_compute_network.vpc.id
  region                   = var.region
  ip_cidr_range            = "10.10.0.0/24"
  private_ip_google_access = true
}

resource "google_compute_subnetwork" "temporal" {
  name                     = "${local.name}-temporal"
  network                  = google_compute_network.vpc.id
  region                   = var.region
  ip_cidr_range            = "10.10.1.0/28"
  private_ip_google_access = true
}

# Private services access, which is how Cloud SQL gets a private IP in this VPC.
# managed shape only.
resource "google_compute_global_address" "sql_range" {
  count         = local.managed ? 1 : 0
  name          = "${local.name}-sql"
  purpose       = "VPC_PEERING"
  address_type  = "INTERNAL"
  prefix_length = 20
  network       = google_compute_network.vpc.id
}

resource "google_service_networking_connection" "sql" {
  count                   = local.managed ? 1 : 0
  network                 = google_compute_network.vpc.id
  service                 = "servicenetworking.googleapis.com"
  reserved_peering_ranges = [google_compute_global_address.sql_range[0].name]
}

# Outbound internet for the VM, which has no public address: pulling images,
# and in the free shape the worker's calls to GitHub and the model provider.
# The one piece of the free shape outside the always-free allowances
# (about $1/month per VM plus $0.045 per GB processed), and cheaper than the
# public IPv4 address that would replace it (about $3.65/month).
resource "google_compute_router" "nat" {
  name    = "${local.name}-nat"
  network = google_compute_network.vpc.id
  region  = var.region
}

resource "google_compute_router_nat" "nat" {
  name                               = "${local.name}-nat"
  router                             = google_compute_router.nat.name
  region                             = var.region
  nat_ip_allocate_option             = "AUTO_ONLY"
  source_subnetwork_ip_ranges_to_nat = "ALL_SUBNETWORKS_ALL_IP_RANGES"
}

# Temporal's frontend, open only to the Cloud Run subnet. Nothing else in or
# out of the network can reach port 7233.
resource "google_compute_firewall" "temporal_frontend" {
  name          = "${local.name}-temporal-frontend"
  network       = google_compute_network.vpc.id
  direction     = "INGRESS"
  source_ranges = [google_compute_subnetwork.run.ip_cidr_range]
  target_tags   = ["temporal"]

  allow {
    protocol = "tcp"
    ports    = ["7233"]
  }
}

# SSH only through Identity-Aware Proxy, never from the internet.
resource "google_compute_firewall" "iap_ssh" {
  name          = "${local.name}-iap-ssh"
  network       = google_compute_network.vpc.id
  direction     = "INGRESS"
  source_ranges = ["35.235.240.0/20"]
  target_tags   = ["temporal"]

  allow {
    protocol = "tcp"
    ports    = ["22"]
  }
}
