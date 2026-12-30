project('isp-dewarp', 'c',
  version: '1.0.0',
  license: 'MIT',
  default_options: [
    'c_std=c11',
    'warning_level=2',
    'optimization=3',
  ],
)

cc = meson.get_compiler('c')
pipewire_dep = dependency('libpipewire-0.3')
vulkan_dep = dependency('vulkan')
threads_dep = dependency('threads')
m_dep = cc.find_library('m', required: false)

glslang = find_program('glslangValidator')
dewarp_spv_h = custom_target('dewarp_nv12_spv.h',
  input: 'src/dewarp_nv12.comp',
  output: 'dewarp_nv12_spv.h',
  command: [glslang, '-V', '--vn', 'dewarp_nv12_spv', '@INPUT@', '-o', '@OUTPUT@'],
)
temporal_spv_h = custom_target('temporal_nv12_spv.h',
  input: 'src/temporal_nv12.comp',
  output: 'temporal_nv12_spv.h',
  command: [glslang, '-V', '--vn', 'temporal_nv12_spv', '@INPUT@', '-o', '@OUTPUT@'],
)

executable('pw-isp-dewarp',
  'src/pw_isp_dewarp.c',
  'src/vk_dewarp.c',
  dewarp_spv_h,
  temporal_spv_h,
  dependencies: [pipewire_dep, vulkan_dep, threads_dep, m_dep],
  install: true,
)
