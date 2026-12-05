# The aurora-silicon Mesa fork (branch aurora-wip), pinned by commit + NAR hash.
# Fetched lazily via pkgs.fetchFromGitHub (pure-eval safe, zero eager downloads).
# Override locally via overlay attribute `mesa-aurora-src`.
{
  owner = "aurora-silicon";
  repo = "mesa";
  rev = "49979634364491631f2fe05ce14961cc096193b0";
  hash = "sha256-lNU919CtGKCYLa1KY7gVHFRCYRr1BVMmWF4/7l/SfqE=";
  version = "26.3.0-devel-aurora-4997963";
}
