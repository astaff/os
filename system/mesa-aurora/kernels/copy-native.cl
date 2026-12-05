/* copy.cl under a name asahi_clc compiles for its native AGX3 targets (g17p, g15s, g16g).
 * asahi_clc's target_supports_program() only emits AGX3 code for an allow-list of
 * internal libagx program names; this is the same copy body as copy.cl, named after one of
 * them, purely as a compiler smoke test. */
__attribute__((reqd_work_group_size(256, 1, 1)))
kernel void libagx_fill_uint4(global const uint *in, global uint *out)
{
   uint i = get_global_id(0);
   out[i] = in[i];
}
