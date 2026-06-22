package sample

import (
	"net/http"

	"github.com/gorilla/mux"
)

// Exercises gorilla/mux route registration shapes for the extractor.
func GorillaRoutes() http.Handler {
	r := mux.NewRouter()

	// HandleFunc + chained .Methods (method lives on the outer call) -> one row per method
	r.HandleFunc("/products", ProductsHandler).Methods("GET", "POST")

	// bare HandleFunc -> matches all methods (ANY)
	r.HandleFunc("/health", HealthHandler)

	// path-first Handle with a handler object -> ANY
	r.Handle("/metrics", metricsHandler)

	// subrouter via PathPrefix().Subrouter() -> prefix applies to s.* registrations
	s := r.PathPrefix("/api").Subrouter()
	s.HandleFunc("/things", ThingsHandler).Methods("PUT")
	s.HandleFunc("/things/{id}", ThingHandler).Methods("GET", "DELETE")

	// decoy: net/http stdlib, NOT gorilla -> must be skipped
	http.HandleFunc("/std", StdHandler)

	return r
}
