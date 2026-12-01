#!/bin/sh
set -eu
. "$(dirname -- "$0")/suite.sh"
suite_test inspection-budget-tests InspectionBudget.swift tests/InspectionBudgetTests.swift
