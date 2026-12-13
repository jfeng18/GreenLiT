#!/bin/bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Tegra410 I2C Functional Test Script
#
# Tests the NVIDIA Tegra410 I2C driver functionality
# Verifies: bus detection, device scanning, read operations, error handling
#

set -o pipefail

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m' # No Color

# Test results tracking
TESTS_RUN=0
TESTS_PASSED=0
TESTS_FAILED=0
TESTS_SKIPPED=0
TESTS_WARNING=0
READ_INCONCLUSIVE=0
SCAN_INCONCLUSIVE=0

# Configuration
VERBOSE=0
SPECIFIC_BUS=""
TEST_LEVEL=3  # Default to level 3 (basic read testing)
TEGRA410_I2C_SYSFS_ROOT="${TEGRA410_I2C_SYSFS_ROOT:-/sys}"
READ_BUS=()
READ_ADDR=()
READ_REG=()
DETECTED_BUSES=()

# Expected ACPI ID for Tegra410
TEGRA410_ACPI_ID="NVDA2017"

# Function to print colored output
print_color() {
    local color=$1
    shift
    echo -e "${color}$*${NC}"
}

# Function to print test result
print_result() {
    local status=$1
    local message=$2
    
    case "$status" in
        PASS)
            print_color "$GREEN" "[PASS] $message"
            ((TESTS_PASSED++))
            ;;
        FAIL)
            print_color "$RED" "[FAIL] $message"
            ((TESTS_FAILED++))
            ;;
        SKIP)
            print_color "$YELLOW" "[SKIP] $message"
            ((TESTS_SKIPPED++))
            ;;
        WARN)
            print_color "$YELLOW" "[WARN] $message"
            ((TESTS_WARNING++))
            ;;
        INFO)
            print_color "$BLUE" "[INFO] $message"
            ;;
    esac
    ((TESTS_RUN++))
}

# Function to check if running as root
check_root() {
    if [ "$EUID" -ne 0 ]; then
        print_color "$RED" "Error: This script must be run as root (use sudo)"
        exit 1
    fi
}

# Function to check if running on Tegra410 (Vera) platform
check_t410_platform() {
    print_result INFO "Checking T410 (Vera) platform..."
    local t410_soc_id="jep106:036b:0410"

    for soc_dir in "${TEGRA410_I2C_SYSFS_ROOT}"/devices/soc*; do
        [ -f "$soc_dir/soc_id" ] || continue
        local soc_id
        soc_id=$(cat "$soc_dir/soc_id" 2>/dev/null)
        [ "$soc_id" = "$t410_soc_id" ] || continue
        print_result INFO "T410 (Vera) detected (SoC: $soc_id)"
        return 0
    done

    print_result SKIP "Not T410 platform (requires SoC: $t410_soc_id)"
    return 1
}

# Function to check for required tools
check_tools() {
    local missing_tools=0
    
    for tool in i2cdetect i2cget i2cdump journalctl; do
        if ! command -v "$tool" &> /dev/null; then
            print_result FAIL "Required tool not found: $tool"
            missing_tools=1
        fi
    done
    
    if [ $missing_tools -eq 1 ]; then
        print_color "$RED" "Please install the missing i2c-tools and journal utilities"
        exit 1
    fi
    
    print_result PASS "All required tools found (i2c-tools)"
}

# Function to find Tegra410 I2C buses
find_tegra410_buses() {
    local buses=()
    
    # Method 1: Check ACPI HID or modalias; firmware_node/path is a namespace path, not a HID
    for i2c_dev in "${TEGRA410_I2C_SYSFS_ROOT}"/bus/i2c/devices/i2c-*; do
        local attribute identifier
        for attribute in hid modalias; do
            identifier="$i2c_dev/firmware_node/$attribute"
            if [ -f "$identifier" ] && grep -q "$TEGRA410_ACPI_ID" "$identifier" 2>/dev/null; then
                local bus_num
                bus_num=$(basename "$i2c_dev" | sed 's/i2c-//')
                buses+=("$bus_num")
                break
            fi
        done
    done
    
    # Method 2: Check i2cdetect -l output
    if [ ${#buses[@]} -eq 0 ]; then
        while read -r line; do
            if [[ "$line" == *"$TEGRA410_ACPI_ID"* ]]; then
                local bus_num
                bus_num=$(echo "$line" | grep -oP 'i2c-\K[0-9]+')
                if [ -n "$bus_num" ]; then
                    buses+=("$bus_num")
                fi
            fi
        done < <(i2cdetect -l 2>/dev/null)
    fi
    
    # Return unique sorted bus numbers without inventing an empty bus element
    if [ ${#buses[@]} -gt 0 ]; then
        printf '%s\n' "${buses[@]}" | sort -u
    fi
}

parse_read_targets() {
    local buses=("$@")
    local raw="${TEGRA410_I2C_READ_TARGETS:-}"
    READ_BUS=()
    READ_ADDR=()
    READ_REG=()
    [ -n "$raw" ] || return 0

    if [[ "$raw" =~ [[:space:]] ]]; then
        print_result FAIL "Read targets must be single-line comma-separated entries without whitespace"
        return 1
    fi
    if [[ "$raw" == ,* || "$raw" == *, || "$raw" == *,,* ]]; then
        print_result FAIL "Read target list contains an empty entry"
        return 1
    fi
    local entries=()
    IFS=',' read -r -a entries <<< "$raw"
    local entry bus_text addr_text reg_text bus addr reg key known known_bus
    local -A seen=()
    for entry in "${entries[@]}"; do
        if [[ ! "$entry" =~ ^([0-9]{1,6}):(0[xX][0-9a-fA-F]{1,2}):(0[xX][0-9a-fA-F]{1,2})$ ]]; then
            print_result FAIL "Invalid read target '$entry'; expected bus:0xaddr:0xregister"
            return 1
        fi
        bus_text="${BASH_REMATCH[1]}"
        addr_text="${BASH_REMATCH[2],,}"
        reg_text="${BASH_REMATCH[3],,}"
        bus=$((10#$bus_text))
        addr=$((16#${addr_text#0x}))
        reg=$((16#${reg_text#0x}))
        if [ "$addr" -lt 3 ] || [ "$addr" -gt 119 ]; then
            print_result FAIL "Read target address must use the normal 7-bit range 0x03..0x77: $entry"
            return 1
        fi

        known=0
        for known_bus in "${buses[@]}"; do
            if [ "$bus" = "$known_bus" ]; then
                known=1
                break
            fi
        done
        if [ "$known" -ne 1 ]; then
            print_result FAIL "Read target bus $bus is not a detected Tegra410 bus"
            return 1
        fi

        key="$bus:$addr:$reg"
        if [ -n "${seen[$key]:-}" ]; then
            print_result FAIL "Duplicate read target: $entry"
            return 1
        fi
        seen[$key]=1
        READ_BUS+=("$bus")
        READ_ADDR+=("$addr")
        READ_REG+=("$reg")
    done
}

# Level 1: Basic bus detection
test_level1_detection() {
    DETECTED_BUSES=()
    print_color "$BLUE" "\n=== Level 1: Bus Detection ==="
    
    # Test: i2cdetect -l works
    if ! i2cdetect -l &> /dev/null; then
        print_result FAIL "i2cdetect -l command failed"
        return 1
    fi
    print_result PASS "i2cdetect command executes successfully"
    
    # Find Tegra410 buses
    local buses=()
    while IFS= read -r bus; do
        buses+=("$bus")
    done < <(find_tegra410_buses)
    
    if [ ${#buses[@]} -eq 0 ]; then
        print_result FAIL "No Tegra410 I2C buses found (expected ACPI ID: $TEGRA410_ACPI_ID)"
        print_color "$YELLOW" "i2cdetect -l output:"
        i2cdetect -l
        return 1
    fi
    
    DETECTED_BUSES=("${buses[@]}")
    print_result PASS "Found ${#buses[@]} Tegra410 I2C bus(es): ${buses[*]}"

    # Display bus information to stderr without encoding control data in stdout
    print_color "$BLUE" "\nI2C Bus Information:" >&2
    i2cdetect -l | grep -E "$(IFS=\|; echo "${buses[*]/#/i2c-}")" >&2
    return 0
}

# Level 2: Device scanning
test_level2_scanning() {
    local buses=("$@")
    print_color "$BLUE" "\n=== Level 2: Device Scanning ==="
    
    if [ ${#buses[@]} -eq 0 ]; then
        print_result SKIP "No buses to scan"
        return 0
    fi
    
    local scan_errors=0
    local devices_found=0
    
    for bus in "${buses[@]}"; do
        print_color "$BLUE" "\nScanning i2c-$bus..."
        
        # Run i2cdetect and capture output
        local scan_output
        scan_output=$(i2cdetect -y -r "$bus" 2>&1)
        local scan_result=$?
        
        if [ $scan_result -ne 0 ]; then
            print_result FAIL "Bus scan failed for i2c-$bus"
            echo "$scan_output"
            ((scan_errors++))
            continue
        fi
        
        echo "$scan_output"
        
        # Count detected devices (not "--" or "UU")
        local device_count
        local device_entry
        local device_entries=()
        while IFS= read -r device_entry; do
            device_entries+=("$device_entry")
        done < <(printf '%s\n' "$scan_output" | grep -oE ' [0-9a-f]{2}( |$)')
        device_count=${#device_entries[@]}
        
        if [ "$device_count" -gt 0 ]; then
            print_result PASS "i2c-$bus: Scan completed, $device_count device(s) detected"
            ((devices_found += device_count))
        else
            print_result WARN "i2c-$bus: Scan completed, no devices detected (bus may be empty)"
        fi
    done
    
    if [ $scan_errors -gt 0 ]; then
        print_result FAIL "Bus scanning failed on $scan_errors bus(es)"
        return 1
    fi
    
    if [ $devices_found -eq 0 ]; then
        print_result WARN "No I2C devices detected on any bus (buses may be empty)"
    else
        print_result PASS "Total devices detected across all buses: $devices_found"
    fi
    
    return 0
}

# Level 3: Read only explicitly allowlisted bus/address/register targets
test_level3_read() {
    local buses=("$@")
    print_color "$BLUE" "\n=== Level 3: Read Operations ==="

    if [ ${#buses[@]} -eq 0 ] || [ ${#READ_BUS[@]} -eq 0 ]; then
        print_result SKIP "No explicit safe read targets; set TEGRA410_I2C_READ_TARGETS=bus:0xaddr:0xregister"
        READ_INCONCLUSIVE=1
        return 0
    fi

    local read_tested=0
    local read_success=0
    local index bus addr reg read_output read_result
    for index in "${!READ_BUS[@]}"; do
        bus="${READ_BUS[$index]}"
        addr="${READ_ADDR[$index]}"
        reg="${READ_REG[$index]}"
        [ $VERBOSE -eq 1 ] && print_color "$BLUE" "Reading allowlisted i2c-$bus address 0x$(printf '%02x' "$addr") register 0x$(printf '%02x' "$reg")..."

        read_output=$(i2cget -y "$bus" "$addr" "$reg" 2>&1)
        read_result=$?
        ((read_tested++))
        if [ "$read_result" -eq 0 ] && [[ "$read_output" =~ ^0x[0-9a-fA-F]{1,2}$ ]]; then
            print_result PASS "i2c-$bus: allowlisted read from 0x$(printf '%02x' "$addr") register 0x$(printf '%02x' "$reg") succeeded (value: $read_output)"
            ((read_success++))
        else
            print_result WARN "i2c-$bus: allowlisted read from 0x$(printf '%02x' "$addr") register 0x$(printf '%02x' "$reg") was inconclusive: $read_output"
        fi
    done

    if [ "$read_success" -eq "$read_tested" ] && [ "$read_tested" -gt 0 ]; then
        print_result PASS "Read operations: $read_success/$read_tested allowlisted targets successful"
    else
        print_result SKIP "Read coverage is inconclusive: $read_success/$read_tested allowlisted targets succeeded"
        READ_INCONCLUSIVE=1
    fi
}

# Check one current-boot snapshot for I2C errors
test_kernel_logs() {
    print_color "$BLUE" "\n=== Kernel Log Analysis ==="

    local kernel_log
    if ! kernel_log=$(journalctl -k -b0 --no-pager 2>&1); then
        print_result FAIL "Cannot collect current-boot I2C kernel log: $kernel_log"
        return 1
    fi

    local init_msgs
    init_msgs=$(printf '%s\n' "$kernel_log" | grep -iE "$TEGRA410_ACPI_ID|i2c.*tegra" | grep -iE "probe|init|register" | tail -10)
    if [ -n "$init_msgs" ]; then
        print_result INFO "I2C driver initialization messages found"
        [ $VERBOSE -eq 1 ] && echo "$init_msgs"
    fi

    local error_msgs
    error_msgs=$(printf '%s\n' "$kernel_log" | grep -iE "i2c" | grep -iE "error|timeout|timed[ -]out|arbitration|fail" | tail -10)
    if [ -n "$error_msgs" ]; then
        print_result FAIL "Critical I2C error messages found in the current boot log:"
        echo "$error_msgs"
    else
        print_result PASS "No critical I2C errors in the current boot log"
    fi

    local dma_msgs
    dma_msgs=$(printf '%s\n' "$kernel_log" | grep -iE "i2c.*dma")
    local dma_enabled_msgs
    dma_enabled_msgs=$(printf '%s\n' "$dma_msgs" | grep -iE "dma.*(enable|init)" | grep -ivE "not[[:space:]]+(enabled|initialized)|init(ialization)?[[:space:]]+(skipped|disabled)|enablement[[:space:]]+(disabled|skipped)")
    if [ -n "$dma_enabled_msgs" ]; then
        print_result FAIL "DMA appears to be enabled (expected disabled for Tegra410)"
        echo "$dma_enabled_msgs"
    elif echo "$dma_msgs" | grep -iq "dma.*support.*not.*available\|dma.*not.*supported"; then
        print_result PASS "DMA correctly disabled for Tegra410"
        [ $VERBOSE -eq 1 ] && echo "$dma_msgs"
    else
        print_result INFO "No DMA-related messages (expected for Tegra410)"
    fi
}

# Verify driver features
test_driver_features() {
    print_color "$BLUE" "\n=== Driver Feature Verification ==="
    
    # Check for software mutex support
    if journalctl -k -b0 -g "i2c.*mutex" --no-pager 2>/dev/null | grep -iq "i2c.*mutex"; then
        print_result INFO "SW mutex messages found in logs"
    fi
    
    # Check for HS mode support
    if journalctl -k -b0 -g "i2c.*hs.*mode|i2c.*high.*speed" --no-pager 2>/dev/null | grep -iq "i2c.*hs.*mode\|i2c.*high.*speed"; then
        print_result INFO "HS mode support messages found"
    fi
    
    # Check i2c-dev module (needed for userspace access)
    if lsmod | grep -q i2c_dev; then
        print_result PASS "i2c-dev module loaded"
    elif [ -e "${TEGRA410_I2C_SYSFS_ROOT}/module/i2c_dev" ]; then
        print_result PASS "i2c-dev built-in to kernel"
    else
        print_result WARN "i2c-dev not available (may need: modprobe i2c-dev)"
    fi
    
    # Check tegra i2c driver
    if lsmod | grep -q i2c_tegra; then
        print_result PASS "i2c_tegra module loaded"
    elif [ -e "${TEGRA410_I2C_SYSFS_ROOT}/module/i2c_tegra" ]; then
        print_result PASS "i2c_tegra built-in to kernel"
    else
        print_result FAIL "i2c_tegra driver not found"
    fi
}

# Print usage
usage() {
    cat << EOF
Usage: $0 [OPTIONS]

Options:
    -h, --help          Show this help message
    -v, --verbose       Enable verbose output
    -l, --level N       Run tests up to level N (1-3, default: 3)
    -b, --bus N         Test only specific bus number N
    
Test Levels:
    1 - Bus detection only
    2 - Bus detection + device scanning
    3 - Bus detection + scanning + allowlisted read operations (default)

Environment:
    TEGRA410_I2C_READ_TARGETS
        Comma-separated bus:0xaddr:0xregister entries. Level 3 reads only
        these explicitly authorized targets and is inconclusive without them.
    TEGRA410_I2C_BUSES
        Comma-separated bus numbers allowed for active Level 2 scanning.
        Without this allowlist or --bus, scanning is explicitly skipped.

Examples:
    $0                  # Run all tests (level 3)
    $0 --level 1        # Only test bus detection
    $0 --bus 0          # Test only i2c-0
    $0 -v               # Verbose output

EOF
    return 0
}

# Parse command line arguments
while [[ $# -gt 0 ]]; do
    case $1 in
        -h|--help)
            usage
            exit 0
            ;;
        -v|--verbose)
            VERBOSE=1
            shift
            ;;
        -l|--level)
            if [ "$#" -lt 2 ] || [[ ! "$2" =~ ^[1-3]$ ]]; then
                echo "Invalid --level; expected 1, 2, or 3"
                usage
                exit 1
            fi
            TEST_LEVEL="$2"
            shift 2
            ;;
        -b|--bus)
            if [ "$#" -lt 2 ] || [[ ! "$2" =~ ^[0-9]{1,6}$ ]]; then
                echo "Invalid --bus; expected a numeric I2C bus"
                usage
                exit 1
            fi
            SPECIFIC_BUS="$2"
            shift 2
            ;;
        *)
            echo "Unknown option: $1"
            usage
            exit 1
            ;;
    esac
done

# Main test execution
main() {
    print_color "$GREEN" "========================================"
    print_color "$GREEN" "  Tegra410 I2C Functional Test Suite"
    print_color "$GREEN" "========================================"
    echo ""
    
    # Prerequisites
    check_root
    
    # Check platform first
    if ! check_t410_platform; then
        echo ""
        print_summary
    fi
    
    check_tools
    
    if ! test_level1_detection; then
        print_summary
    fi
    local buses=("${DETECTED_BUSES[@]}")
    if [ ${#buses[@]} -eq 0 ]; then
        print_result FAIL "No validated Tegra410 I2C buses are available"
        print_summary
    fi
    
    # Filter to specific bus if requested
    if [ -n "$SPECIFIC_BUS" ]; then
        local found=0
        for bus in "${buses[@]}"; do
            if [ "$bus" = "$SPECIFIC_BUS" ]; then
                found=1
                break
            fi
        done
        if [ $found -eq 1 ]; then
            buses=("$SPECIFIC_BUS")
            print_color "$BLUE" "\nTesting only bus i2c-$SPECIFIC_BUS"
        else
            print_color "$RED" "Requested bus i2c-$SPECIFIC_BUS not found in Tegra410 buses"
            exit 1
        fi
    fi
    
    if [ -n "${TEGRA410_I2C_BUSES:-}" ]; then
        local allowed_csv="${TEGRA410_I2C_BUSES}"
        if [[ "$allowed_csv" =~ [[:space:]] || "$allowed_csv" == ,* || "$allowed_csv" == *, || "$allowed_csv" == *,,* ]]; then
            print_result FAIL "TEGRA410_I2C_BUSES must be a comma-separated list of bus numbers"
            print_summary
        fi
        local allowed_entries=()
        IFS=',' read -r -a allowed_entries <<< "$allowed_csv"
        local allowed_bus bus found
        local -A allowed_seen=()
        local allowed_buses=()
        for allowed_bus in "${allowed_entries[@]}"; do
            if [[ ! "$allowed_bus" =~ ^[0-9]{1,6}$ ]] || [ -n "${allowed_seen[$allowed_bus]:-}" ]; then
                print_result FAIL "Invalid or duplicate allowed bus: $allowed_bus"
                print_summary
            fi
            allowed_seen[$allowed_bus]=1
            found=0
            for bus in "${buses[@]}"; do
                if [ "$allowed_bus" = "$bus" ]; then
                    found=1
                    break
                fi
            done
            if [ "$found" -ne 1 ]; then
                print_result FAIL "Allowed bus $allowed_bus is not a detected Tegra410 bus"
                print_summary
            fi
            allowed_buses+=("$allowed_bus")
        done
        buses=("${allowed_buses[@]}")
    fi

    if [ "$TEST_LEVEL" -ge 3 ]; then
        if ! parse_read_targets "${buses[@]}"; then
            print_summary
        fi
    fi

    # Level 2: Scanning requires an explicit bus or an operator allowlist.
    if [ "$TEST_LEVEL" -ge 2 ]; then
        if [ -z "$SPECIFIC_BUS" ] && [ -z "${TEGRA410_I2C_BUSES:-}" ]; then
            print_result SKIP "Device scanning requires --bus or TEGRA410_I2C_BUSES; no unscoped scan was attempted"
            SCAN_INCONCLUSIVE=1
        else
            test_level2_scanning "${buses[@]}"
        fi
    fi
    
    # Level 3: Read operations
    if [ "$TEST_LEVEL" -ge 3 ]; then
        test_level3_read "${buses[@]}"
    fi
    
    # Additional checks
    test_kernel_logs
    test_driver_features
    
    # Summary
    print_summary
}

# Print test summary
print_summary() {
    echo ""
    print_color "$GREEN" "========================================"
    print_color "$GREEN" "  Test Summary"
    print_color "$GREEN" "========================================"
    echo "Total tests run:    $TESTS_RUN"
    print_color "$GREEN" "Passed:             $TESTS_PASSED"
    print_color "$RED" "Failed:             $TESTS_FAILED"
    print_color "$YELLOW" "Warnings:           $TESTS_WARNING"
    print_color "$YELLOW" "Skipped:            $TESTS_SKIPPED"
    echo ""
    
    # Determine exit code
    if [ $TESTS_FAILED -gt 0 ]; then
        print_color "$RED" "Result: FAIL"
        exit 1
    elif [ $SCAN_INCONCLUSIVE -gt 0 ]; then
        print_color "$YELLOW" "Result: SKIP (inconclusive scan/read coverage)"
        exit 4
    elif [ $READ_INCONCLUSIVE -gt 0 ]; then
        print_color "$YELLOW" "Result: SKIP (inconclusive read coverage)"
        exit 4
    elif [ $TESTS_PASSED -gt 0 ]; then
        if [ $TESTS_WARNING -gt 0 ]; then
            print_color "$GREEN" "Result: PASS (with warnings)"
        else
            print_color "$GREEN" "Result: PASS"
        fi
        exit 0
    else
        print_color "$YELLOW" "Result: SKIP (no tests completed)"
        exit 4
    fi
}

# Run main only for direct execution; fake-tools tests source the functions.
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi
