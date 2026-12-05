/* Track G cross-check kernel: out[i] = in[i] (u32).
 * asahi_clc builds every entry point as a precompiled kernel and requires a
 * fixed local size (nir_precompiled_build_variant asserts on workgroup_size);
 * 256 matches our bare-metal launch (grid 0x1000, group 0x100). */
__attribute__((reqd_work_group_size(256, 1, 1)))
kernel void copy(global const uint *in, global uint *out)
{
   uint i = get_global_id(0);
   out[i] = in[i];
}
