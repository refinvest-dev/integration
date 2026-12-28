// Local acceptance runner. The harness builds it into the Go module via an overlay.
package main

import (
	"context"
	"crypto/x509"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"regexp"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/refinvest-dev/trading-review-api/internal/bootstrap"
	"github.com/refinvest-dev/trading-review-api/internal/modules/tradingrecord/contract/bookdelete"
	recorddeletion "github.com/refinvest-dev/trading-review-api/internal/modules/tradingrecord/deletion"
	"github.com/refinvest-dev/trading-review-api/internal/platform/database"
)

const requestID = 9223372036854775805

func main() {
	if err := run(); err != nil {
		for _, known := range []error{bookdelete.ErrNormalizationReceipt, bookdelete.ErrNormalizationConflict,
			bookdelete.ErrNormalizationUnavailable, bookdelete.ErrLeaseLost, bookdelete.ErrIntegrity,
			bookdelete.ErrExecutionControl, bookdelete.ErrUnavailable, context.DeadlineExceeded} {
			if errors.Is(err, known) {
				fmt.Fprintln(os.Stderr, known)
				os.Exit(1)
			}
		}
		fmt.Fprintln(os.Stderr, "fixture runner failed")
		os.Exit(1)
	}
}

func run() error {
	if len(os.Args) != 2 {
		return errors.New("invalid action")
	}
	cfg, err := pgxpool.ParseConfig(os.Getenv("TRADING_REVIEW_DATABASE_URL"))
	if err != nil || cfg.ConnConfig.Database != "refinvest_integration" || cfg.ConnConfig.Host != "127.0.0.1" ||
		len(cfg.ConnConfig.Fallbacks) != 0 || !regexp.MustCompile(`^tnorm_[0-9a-f]{12}$`).MatchString(cfg.ConnConfig.RuntimeParams["search_path"]) {
		return errors.New("unsafe fixture database")
	}

	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	pool, err := pgxpool.NewWithConfig(ctx, cfg)
	if err != nil {
		return err
	}
	defer pool.Close()

	var db, schema string
	if err := pool.QueryRow(ctx, "SELECT current_database(),current_schema()").Scan(&db, &schema); err != nil ||
		db != "refinvest_integration" || schema != cfg.ConnConfig.RuntimeParams["search_path"] {
		return errors.New("fixture schema unavailable")
	}
	runner, err := database.NewRunner(pool, database.Options{
		CleanupTimeout: 3 * time.Second,
		ObserveCleanup: func(error) { fmt.Fprintln(os.Stderr, "fixture transaction cleanup failed") },
	})
	if err != nil {
		return err
	}

	switch os.Args[1] {
	case "admit":
		admit, err := bootstrap.NewBookDeletionAdmission(pool, runner)
		if err != nil {
			return err
		}
		receipt, err := admit(ctx, bookdelete.Command{
			OwnerID: "9007199254740993", BookID: "9223372036854775807", Key: "fixture.go-delete",
		}, 1, requestID)
		if err != nil {
			return err
		}
		return json.NewEncoder(os.Stdout).Encode(receipt)
	case "step":
		return step(ctx, pool, runner)
	default:
		return errors.New("invalid action")
	}
}

func step(ctx context.Context, pool *pgxpool.Pool, runner *database.Runner) error {
	worker, err := bootstrap.NewBookDeletionWorker(pool, runner)
	if err != nil {
		return err
	}
	claim, err := worker.Claim(ctx, 30*time.Second)
	if err != nil {
		return err
	}
	respond := func(state string, retry int64) error {
		return json.NewEncoder(os.Stdout).Encode(map[string]any{"state": state, "retryAfterSeconds": retry})
	}
	if claim == nil {
		return respond("NOT_DUE", 0)
	}
	if claim.RequestID != requestID {
		return errors.New("unexpected request")
	}
	lease := *claim
	if lease.Phase == bookdelete.PhaseRequested {
		lease, err = worker.BeginCancellation(ctx, lease)
		if err != nil {
			return err
		}
	}

	ca, err := os.ReadFile(os.Getenv("FIXTURE_COMPUTE_CA"))
	roots := x509.NewCertPool()
	if err != nil || !roots.AppendCertsFromPEM(ca) {
		return errors.New("fixture trust unavailable")
	}
	execute, closeCompute, err := bootstrap.PrepareBookNormalizationWorker(pool, runner, recorddeletion.NormalizationOptions{
		Origin: os.Getenv("FIXTURE_COMPUTE_ORIGIN"), RootCAs: roots, Timeout: 5 * time.Second,
		Credential: func(context.Context) (string, error) { return os.Getenv("REFINVEST_INTERNAL_API_KEY"), nil },
	})
	if err != nil {
		return err
	}
	defer closeCompute()
	outcome, err := execute(ctx, lease)
	if err != nil {
		return err
	}
	switch {
	case outcome.RetryAfter > 0:
		return respond("PENDING", int64(outcome.RetryAfter/time.Second))
	case !outcome.VerifiedAbsentAt.IsZero():
		return respond("ABSENT", 0)
	default:
		return respond("NO_WORK", 0)
	}
}
