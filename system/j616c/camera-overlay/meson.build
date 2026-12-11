project('camera-overlay', 'c',
  version: '0.5.0',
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
dl_dep = cc.find_library('dl', required: false)

overlay_data_dir = get_option('prefix') / get_option('datadir') / 'cam-overlay'

c_args = [
  '-DCAM_OVERLAY_DEFAULT_DIR="' + overlay_data_dir + '"',
]
if cc.has_argument('-march=armv8.2-a+fp16+fp16fml')
  c_args += ['-march=armv8.2-a+fp16+fp16fml']
endif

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

overlay_common_src = files(
  'src/ane_pose_engine.c',
  'src/neon_conv_f16.c',
  'src/svg_overlay.c',
)

executable('pw-isp-dewarp',
  'src/pw_isp_dewarp.c',
  'src/vk_dewarp.c',
  'src/nv12_overlay.c',
  overlay_common_src,
  dewarp_spv_h,
  temporal_spv_h,
  c_args: c_args,
  dependencies: [pipewire_dep, vulkan_dep, threads_dep, m_dep, dl_dep],
  install: true,
)

executable('pw-uvc-overlay',
  'src/pw_uvc_overlay.c',
  'src/v4l2_cam.c',
  'src/pw_vcam.c',
  overlay_common_src,
  c_args: c_args,
  dependencies: [threads_dep, m_dep, dl_dep],
  install: true,
)

test_bin = executable('test-camera-overlay',
  'src/test_camera_overlay.c',
  overlay_common_src,
  c_args: c_args,
  dependencies: [threads_dep, m_dep, dl_dep],
  install: false,
)

test('camera-overlay-unit',
  test_bin,
  args: [meson.current_source_dir() / 'assets'],
)

install_data(
  'assets/reindeer_horns.svg',
  'assets/santa_hat.svg',
  'assets/dizzy_star.svg',
  'assets/pelican_bicycle.svg',
  'assets/pelican_wheel.svg',
  install_dir: get_option('datadir') / 'cam-overlay',
)
