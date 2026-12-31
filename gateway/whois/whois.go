// Package whois asks the virtax worker which machine is calling. The worker knows its machines by their network
// devices, so the answer does not rest on anything the machine says of itself, and an address that was given to
// another machine meanwhile gives that other machine.
package whois

import (
	"context"
	"errors"
	"net"
	"net/netip"
	"strings"
	"time"

	"google.golang.org/grpc"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/grpc/status"

	"github.com/sidkhuntia/takeback/gateway/whois/hostedpb"
)

//go:generate protoc --go_out=.. --go_opt=module=github.com/sidkhuntia/takeback/gateway --go-grpc_out=.. --go-grpc_opt=module=github.com/sidkhuntia/takeback/gateway -I. hosted.proto

// Label is where the engine writes a machine's timeline. Only a caller of virtax's API can set it.
const Label = "takeback-timeline"

// ErrNoMachine says that the caller is not a machine of this worker.
var ErrNoMachine = errors.New("no machine on this worker has this address")

type Machine struct {
	ID       string
	Name     string
	Timeline string // empty for a machine that is not part of a run
}

type Worker struct{ hosted hostedpb.HostedClient }

func Dial(socket string) (*Worker, error) {
	c, err := grpc.NewClient("unix:"+socket, grpc.WithTransportCredentials(insecure.NewCredentials()))
	if err != nil {
		return nil, err
	}
	return &Worker{hostedpb.NewHostedClient(c)}, nil
}

// Is names the machine behind an address.
func (w *Worker) Is(ctx context.Context, caller net.Addr) (Machine, error) {
	at, err := netip.ParseAddrPort(caller.String())
	if err != nil {
		return Machine{}, err
	}
	ctx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	p, err := w.hosted.WhoIs(ctx, &hostedpb.WhoIsRequest{Address: at.Addr().Unmap().String()})
	if err != nil {
		if strings.Contains(status.Convert(err).Message(), ErrNoMachine.Error()) {
			return Machine{}, ErrNoMachine
		}
		return Machine{}, err
	}
	return Machine{ID: p.Id, Name: p.Name, Timeline: p.Labels[Label]}, nil
}
