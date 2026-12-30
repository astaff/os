# The aurora-silicon Mesa fork (branch aurora-wip), pinned by commit + NAR hash.
# Fetched lazily via pkgs.fetchFromGitHub (pure-eval safe, zero eager downloads).
# Override locally via overlay attribute `mesa-aurora-src`.
{
  owner = "aurora-silicon";
  repo = "mesa";
  rev = "e48bfa882d9bf989143e5284d52fce2e75751cbf";
  hash = "sha256-GCXU+eDhPz6owN2TS4VP9ilgR2FOGsJxu9lBbDBiqXg=";
  version = "27.0.0-devel-aurora-e48bfa8";
}
