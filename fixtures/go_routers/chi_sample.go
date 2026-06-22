package sample

import (
	"net/http"

	"github.com/go-chi/chi/v5"
)

// Exercises chi route registration shapes for the extractor.
func ChiRoutes() http.Handler {
	r := chi.NewRouter()

	// direct capitalized method funcs
	r.Get("/users", listUsers)
	r.Post("/users", createUser)
	r.Delete("/users/{id}", deleteUser)

	// explicit method + path
	r.Method("GET", "/health", healthHandler)
	r.MethodFunc("PUT", "/config", configHandler)

	// path-first Handle (no method filter)
	r.Handle("/static", staticHandler)

	// nested Route closures -> stacked lexical prefixes (note shadowed r)
	r.Route("/api", func(r chi.Router) {
		r.Get("/status", statusHandler)
		r.Route("/v1", func(r chi.Router) {
			r.Get("/users", listV1Users)
			r.Post("/users", createV1User)
		})
	})

	// Group has no path prefix -- only middleware scope
	r.Group(func(r chi.Router) {
		r.Get("/grouped", groupedHandler)
	})

	// Mount: sub-routes live in another constructor -> skipped day one
	r.Mount("/admin", adminRouter())

	// decoys that must NOT be treated as routes
	val := r.Get // not a call
	_ = val
	ctx := newCtx()
	_ = ctx.Get("session-key") // common getter, 1 non-path arg

	return r
}
