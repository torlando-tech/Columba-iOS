#!/usr/bin/env ruby
# frozen_string_literal: true

warn <<~MESSAGE
  support/enable-rnode.rb is retired because project-wide feature mutation can
  leak host-specific behavior across the unified app target. Use the single
  ColumbaApp target and Columba scheme; reconcile with:
    ruby support/configure-unified-hosting.rb
MESSAGE
exit 1
