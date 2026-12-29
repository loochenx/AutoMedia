package pipeline

import (
	"errors"
	"fmt"
)

type Lane string

const (
	LaneExpress    Lane = "express"
	LaneUnattended Lane = "unattended"
)

type Stage string

const (
	StageSearch   Stage = "search"
	StageSelect   Stage = "select"
	StageTransfer Stage = "transfer"
	StageOrganize Stage = "organize"
	StageDeliver  Stage = "deliver"
)

type Status string

const (
	StatusQueued          Status = "queued"
	StatusRunning         Status = "running"
	StatusWaitingResource Status = "waiting_resource"
	StatusWaitingUser     Status = "waiting_user"
	StatusSucceeded       Status = "succeeded"
	StatusFailed          Status = "failed"
	StatusCancelled       Status = "cancelled"
)

type TransferState string

const (
	TransferPreparing     TransferState = "preparing"
	TransferSubmitting    TransferState = "submitting"
	TransferPolling       TransferState = "polling"
	TransferUnknownRemote TransferState = "unknown_remote"
	TransferReady         TransferState = "ready"
	TransferCleaned       TransferState = "cleaned"
	TransferFailed        TransferState = "failed"
	TransferCancelled     TransferState = "cancelled"
)

var (
	ErrIllegalTransition = errors.New("illegal pipeline state transition")
)

type State struct {
	Stage  Stage  `json:"stage"`
	Status Status `json:"status"`
}

func (s State) IsTerminal() bool {
	return s.Status == StatusSucceeded || s.Status == StatusFailed || s.Status == StatusCancelled
}

// CanTransition enforces the orthogonal stage x status transition table.
func CanTransition(from, to State) bool {
	if from.IsTerminal() {
		return false
	}
	if to.Status == StatusCancelled || to.Status == StatusFailed {
		return true
	}
	// Same-stage transitions
	if from.Stage == to.Stage {
		switch from.Status {
		case StatusQueued:
			return to.Status == StatusRunning
		case StatusRunning:
			return to.Status == StatusWaitingResource ||
				to.Status == StatusWaitingUser ||
				(from.Stage == StageDeliver && to.Status == StatusSucceeded)
		case StatusWaitingResource, StatusWaitingUser:
			return to.Status == StatusQueued
		default:
			return false
		}
	}
	// Cross-stage forward transitions (and controlled transfer -> search failover)
	switch from.Stage {
	case StageSearch:
		return from.Status == StatusRunning && to.Stage == StageSelect && to.Status == StatusQueued
	case StageSelect:
		return (from.Status == StatusRunning || from.Status == StatusWaitingUser) &&
			to.Stage == StageTransfer && to.Status == StatusQueued
	case StageTransfer:
		if from.Status == StatusRunning && to.Stage == StageOrganize && to.Status == StatusQueued {
			return true
		}
		// Automatic failover back to search when a share link is dead
		if from.Status == StatusRunning && to.Stage == StageSearch && to.Status == StatusQueued {
			return true
		}
		return false
	case StageOrganize:
		return from.Status == StatusRunning && to.Stage == StageDeliver && to.Status == StatusQueued
	default:
		return false
	}
}

func ValidateTransition(from, to State) error {
	if !CanTransition(from, to) {
		return fmt.Errorf("%w: (%s/%s) -> (%s/%s)", ErrIllegalTransition, from.Stage, from.Status, to.Stage, to.Status)
	}
	return nil
}

// RecoverAfterCrash enforces Write-Ahead Intent safety: any transfer interrupted
// while in "submitting" state MUST move to "unknown_remote" for manual reconciliation
// rather than blindly re-submitting to 115.
func RecoverAfterCrash(state TransferState) TransferState {
	if state == TransferSubmitting {
		return TransferUnknownRemote
	}
	return state
}
