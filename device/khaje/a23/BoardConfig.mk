# Build-only board settings for the SM6225 / Adreno 610 graphics backend.
# Inherit generic arm64 product settings; no kernel or boot image is built.
include build/make/target/board/generic_arm64/BoardConfig.mk

TARGET_BOARD_PLATFORM := sm6225
TARGET_BOOTLOADER_BOARD_NAME := sm6225

SOONG_CONFIG_NAMESPACES += minigbm
SOONG_CONFIG_minigbm += platform
SOONG_CONFIG_minigbm_platform := msm
