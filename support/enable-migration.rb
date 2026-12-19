#!/usr/bin/env ruby
# frozen_string_literal: true

warn <<~MESSAGE
  support/enable-migration.rb is retired because project-wide feature mutation
  is incompatible with the unified hosting source graph.
  Use the single ColumbaApp target and Columba scheme; reconcile with:
    ruby support/configure-unified-hosting.rb
MESSAGE
exit 1
