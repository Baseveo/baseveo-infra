//go:build !everypermission

package sandbox

import "strings"

// permissions are those of Deno, the second barrier. variables are the only ones it can read.
func permissions(variables []string) []string {
	allowed := []string{"--allow-net", "--allow-read=/run/call/in.sock,/platform,/function,/tmp", "--allow-write=/run/call/in.sock,/tmp"}
	if len(variables) > 0 { // An empty list would mean all of them.
		allowed = append(allowed, "--allow-env="+strings.Join(variables, ","))
	}
	return allowed
}
